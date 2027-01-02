from pydantic import TypeAdapter
from sqlalchemy import literal, or_, select, update
from sqlalchemy import inspect
from collections import OrderedDict
from copy import deepcopy
from datetime import timedelta
from threading import Lock
from types import SimpleNamespace
from weakref import WeakKeyDictionary
from apps.api import models as m
from apps.api.auth import person_access
from apps.api.errors import require
from apps.api.serialization import TYPED_LEAVE_TEXT, record
from packages.contracts.schemas import Email
from packages.domain.time import local_midnight


EMAIL_ADAPTER = TypeAdapter(Email)
SQL_IN_READ_CHUNK_SIZE = 5_000

def sql_in_read_chunk_size(db=None):
    """Return a safe, large batch size for read-only IN queries.

    Write workers keep their configured batch size. Read queries can use one
    statement for ordinary pages while staying below SQLite/PostgreSQL bind limits.
    """
    return SQL_IN_READ_CHUNK_SIZE


def chunked_ids(values, size=None, *, db=None):
    """Yield bounded ID batches, respecting the configured write chunk size."""
    values = list(dict.fromkeys(values))
    if not values:
        return
    explicit_size = size is not None
    if size is None:
        settings = db.get_bind().get_execution_options().get("rota_write_settings") if db is not None else None
        size = getattr(settings, "bulk_chunk_size", 500)
    if not explicit_size and db is not None and db.get_bind().dialect.name == "sqlite":
        # bulk_chunk_size is a write/worker setting. SQLite 3.32+ accepts up to
        # 32,766 bound parameters, so ordinary reads use an explicit size when
        # they need large IN lists rather than shrinking all callers here.
        size = min(size, 500)
    size = max(1, int(size))
    for index in range(0, len(values), size):
        yield values[index:index + size]


def query_in_chunks(db, query, column, values, *, size=None):
    """Execute a query with an IN predicate in dialect-safe batches and concatenate rows."""
    if size is None:
        size = sql_in_read_chunk_size(db)
    rows = []
    for batch in chunked_ids(values, size, db=db):
        rows.extend(db.execute(query.where(column.in_(batch))))
    return rows

# A statement takes 65,535 values. One rota holds at most 1,500 sessions, but any number of rotas can lie around it.
NAMED_PER_READ = 10_000

CATALOGUES = {
    "contact_types": m.ContactType,
    "date_sets": m.DateSet,
    "leave_types": m.LeaveType,
    "department_content": m.DepartmentContent,
    "event_types": m.EventType, "events": m.Event,
    "operating_calendars": m.OperatingCalendar, "resource_pools": m.ResourcePool,
    "categories": m.Category, "capabilities": m.Capability, "location_types": m.LocationType,
    "locations": m.Location, "services": m.Service, "people": m.Person, "tags": m.Tag,
    "assignment_types": m.AssignmentType, "programmes": m.Programme, "rotation_types": m.RotationType,
    "cohorts": m.Cohort, "rotations": m.Rotation, "recurring_series": m.RecurringSeries,
    "programme_memberships": m.ProgrammeMembership,
    "mentorships": m.Mentorship,
    "programme_calendar_entries": m.ProgrammeCalendarEntry,
    "rotation_templates": m.RotationTemplate,
    "rotation_type_service_grants": m.RotationTypeServiceGrant,
}
# Training records: admins, coordinators and programme leads keep them (commands.command_roles, catalogue.write_catalogue).
PROGRAMME_CATALOGUES = frozenset({"rotation_types", "programmes", "cohorts", "rotations", "programme_memberships", "mentorships",
                                  "programme_calendar_entries", "rotation_templates", "rotation_type_service_grants"})


def is_department_content_write(kind, payload):
    return (kind in {"catalogue.create", "catalogue.update", "catalogue.bulk_update", "catalogue.undo_create"}
            and payload.get("catalogue") == "department_content")


def omitted_update_fields(value, saved):
    """Carry forward stored fields that were absent from the validated request."""
    return {key: saved[key] for key in type(value).model_fields if key in saved and key not in value.model_fields_set}


# The swap reviewers (services/swaps.py). With the two swappers, only they read who swapped with whom.
SWAP_NAME_READERS = ("coordinator", "approver")
SWAP_SUFFIX = " · swap "


def may_name_swap(roles, person_id, swap_people):
    return bool(set(roles) & set(SWAP_NAME_READERS)) or (person_id is not None and person_id in swap_people)


def neutral_rota_names(db, labels):
    """Only a matching root (non-amendment, non-swap) workspace can vouch for words after the separator.

    Follow same-department base_publication_id chains in one query, capped in depth.
    A missing root, inconsistent swap link, or unmatched stored copy keeps the conservative cut.
    """
    result = dict(labels)
    ambiguous = [wid for wid, name in result.items() if name and SWAP_SUFFIX in name]
    if not ambiguous:
        return result
    W, P, S = m.Workspace, m.Publication, m.SwapRequest
    chain = select(
        W.id.label("requested"), W.id, W.department_id, W.base_publication_id, W.name,
        literal(0).label("depth"),
    ).where(W.id.in_(ambiguous)).cte(recursive=True)
    c = chain.c
    chain = chain.union_all(
        select(c.requested, W.id, W.department_id, W.base_publication_id, W.name, (c.depth + 1).label("depth"))
        .select_from(chain)
        .outerjoin(S, (S.workspace_id == c.id) & (S.department_id == c.department_id))
        .join(P, (P.id == c.base_publication_id) & (P.department_id == c.department_id))
        .join(W, (W.id == P.workspace_id) & (W.department_id == c.department_id))
        .where(
            c.base_publication_id.is_not(None),
            c.depth < 64,
            S.id.is_(None) | (S.publication_id == c.base_publication_id),
        )
    )
    own = dict(db.execute(
        select(chain.c.requested, chain.c.name)
        .outerjoin(S, (S.workspace_id == chain.c.id) & (S.department_id == chain.c.department_id))
        .where(chain.c.base_publication_id.is_(None), S.id.is_(None))
    ).all())
    for wid in ambiguous:
        name, source = result[wid], own.get(wid)
        if source and (name == source or name.startswith(source + SWAP_SUFFIX)):
            result[wid] = source
        else:
            result[wid] = name.partition(SWAP_SUFFIX)[0]
    return result


def neutral_rota_name(db, workspace):
    if not workspace.name or SWAP_SUFFIX not in workspace.name:
        return workspace.name
    return neutral_rota_names(db, {workspace.id: workspace.name})[workspace.id]


def neutral_notification_title(title, own_name=None):
    """Keep only verified rota words and known publication wording, even for cut legacy labels."""
    if not title or SWAP_SUFFIX not in title:
        return title
    for before, after in (("", " published"), ("", " was replaced"), ("Your duties in ", " changed"),
                          ("Your duty in ", " goes on")):
        if title.startswith(before) and title.endswith(after):
            label = title[len(before):-len(after)]
            if own_name and (label == own_name or label.startswith(own_name + SWAP_SUFFIX)):
                return before + own_name + after
    outcome = next((end for end in (" published", " was replaced", " changed", " goes on") if title.endswith(end)), "")
    return title.partition(SWAP_SUFFIX)[0] + outcome


def shortened(text, room):
    """`text` within `room` letters; one that was cut says so ("…")."""
    return text if len(text) <= room else text[:room - 1].rstrip() + "…"


def rota_names(db, roles, person_id, labels):
    """{workspace_id: label} for this reader, from {workspace_id: stored label}, with one query per table.

    A swap amendment says who swapped (from the owning swap row, never the stored label) only to the swap reviewers
    and the two swappers; everyone else reads the rota's own name.
    """
    labels = neutral_rota_names(db, labels)
    swaps = {row.workspace_id: row for row in db.scalars(select(m.SwapRequest).where(
        m.SwapRequest.workspace_id.in_(labels)))} if labels else {}
    swaps = {wid: row for wid, row in swaps.items()
             if may_name_swap(roles, person_id, {row.proposer_person_id, row.recipient_person_id})}
    ids = {pid for row in swaps.values() for pid in (row.proposer_person_id, row.recipient_person_id) if pid}
    people = dict(db.execute(select(m.Person.id, m.Person.display_name).where(m.Person.id.in_(ids))).all()) if ids else {}

    def label(workspace_id, name):
        base, row = name, swaps.get(workspace_id)
        if row is None:
            return base
        # Words, not an arrow: they keep who gives before who takes in whatever letters the names are written.
        direction = "to" if row.kind == "give" else "with"
        giver, taker = (people.get(pid, 'colleague') for pid in (row.proposer_person_id, row.recipient_person_id))
        # At most 160 letters: the rota's name gives way first, down to 20, then the longer of the two people's names.
        room = 160 - len(f"{SWAP_SUFFIX} {direction} ") - min(len(base), 20)
        giver, taker = (shortened(giver, max(room // 2, room - len(taker))), shortened(taker, max(room // 2, room - len(giver))))
        swap = f"{SWAP_SUFFIX}{giver} {direction} {taker}"
        return shortened(base, 160 - len(swap)) + swap
    return {workspace_id: label(workspace_id, name) for workspace_id, name in labels.items()}


# What the list of published rotas shows from each stored copy. A database guard keeps the copy from ever changing, and
# reading it takes about 50 ms for a large rota, so each is read once per process.
_PUBLICATION_LABELS = WeakKeyDictionary()  # engine -> {(department, publication): (name, has a quota report)}
_PUBLICATION_LABELS_LOCK = Lock()
_PUBLICATION_LABELS_LIMIT = 2_000


def publication_labels(db, department_id, publication_ids):
    """{publication_id: (stored name, has a quota report)}. The caller has already chosen what this reader may see."""
    with _PUBLICATION_LABELS_LOCK:
        kept = _PUBLICATION_LABELS.setdefault(db.get_bind().engine, OrderedDict())
        found = {}
        for ident in publication_ids:
            if (department_id, ident) in kept:
                kept.move_to_end((department_id, ident))
                found[ident] = kept[department_id, ident]
    missing = [ident for ident in publication_ids if ident not in found]
    if missing:
        read = {ident: (name, quotas) for ident, name, quotas in db.execute(select(m.Publication.id,
            m.Publication.snapshot["workspace"]["name"].as_string(),
            m.Publication.snapshot["quota_report"].as_string().is_not(None)).where(
            m.Publication.department_id == department_id, m.Publication.id.in_(missing)))}
        found.update(read)
        with _PUBLICATION_LABELS_LOCK:
            kept.update({(department_id, ident): label for ident, label in read.items()})
            while len(kept) > _PUBLICATION_LABELS_LIMIT:
                kept.popitem(last=False)
    return found


def visible_rota_name(db, actor, workspace_id, name):
    return rota_names(db, actor.roles, actor.person_id, {workspace_id: name})[workspace_id]


def scoped(db, cls, object_id, actor, *, options=(), include_withdrawn=False, department_people=None):
    require(bool(object_id), "TARGET_REQUIRED", "A target record is required")
    if cls is m.Person:
        return person_access(db, actor, object_id, department_people=department_people)
    row = (db.info.get('bulk', {}).get('relationship_references', {}).get((cls, object_id))
           or db.info.get('bulk_relationship_references', {}).get((cls, object_id))) if not options else None
    if row is not None:
        state = inspect(row)
        if state.session is not db or state.deleted:
            row = None
    row = row or db.get(cls, (actor.department_id, object_id) if cls is m.ContactType else object_id, options=options,
                       execution_options={'include_withdrawn': include_withdrawn})
    require(row is not None and row not in db.deleted and (include_withdrawn or not getattr(row, 'withdrawn', False)),
            "NOT_FOUND", "Record not found", 404)
    require(getattr(row, "department_id", None) == actor.department_id,
            "NOT_FOUND", "Record not found", 404)
    if isinstance(row, (m.DepartmentContent, m.Event, m.EventOccurrence)):
        from .notification_audience import source_visibility
        visible = source_visibility(db, actor, cls)
        if visible is not True:
            require(db.scalar(select(cls.id).where(cls.id == row.id, visible)) is not None,
                    "NOT_FOUND", "Record not found", 404)
    if isinstance(row, m.Workspace):
        from .workspace_access import check_visible
        check_visible(db, actor, row)
    if isinstance(row, m.Job) and row.kind in {'merge_preview', 'merge_apply'}:
        require(row.requested_by == actor.identity_id, 'NOT_FOUND', 'Record not found', 404)
    return row


def expected(row, value):
    require(value is not None, "REVISION_REQUIRED", "Use the current revision when saving", 428)
    require(row.revision == value, "STALE_REVISION", "Another session changed this record; reload and reconcile", 409,
            {"current_revision": row.revision})


def require_import_unapplied(batch, applied_status="applied", *, has_unapplied_part=True):
    require(batch.status != applied_status and has_unapplied_part, "IMPORT_ALREADY_APPLIED",
            "This import is already applied. Upload the sheet again to review new changes.", 409)


def local_date_span(start, end, timezone):
    try:
        return local_midnight(start, timezone), local_midnight(end, timezone)
    except (ValueError, OverflowError):
        require(False, "INTERVAL_DATES", "Choose dates representable in the organisation's timezone")


def batch_input_invalidations(operation):
    """Compatibility decorator: input writes no longer destroy frozen preparation."""
    return operation


def bump_inputs(db, actor, availability=False):
    # Compatibility marker retained for callers during the listener migration.
    # ``Session.before_flush`` is the only revision authority; explicit calls
    # cannot double-bump or disagree with the table-derived classification.
    return None


def history(db, actor, kind, row, reason, *, snapshot_extra=None):
    if snapshot_extra is None:
        history_many(db, actor, [(kind, row, reason)])
    else:
        history_many(db, actor, [(kind, row, reason)], snapshot_extra=snapshot_extra)


# DELIVERY § Rollback-safe stored formats, reader first: the code reads rule history and Undo payloads with and
# without the fields below, and writes only the previous format (none of them) until a separate follow-up switches this
# constant once every rollback target has the reader. Operators cannot change it.
RULE_PROVENANCE_WRITER = False
# The history fields the new format adds: an approval's place in the order of writes, the rule that retired a version
# (None: retired by hand) and the retirement that brought one back.
RULE_PROVENANCE_FIELDS = ("approval_order", "retired_by", "restored_by")


def history_many(db, actor, entries, *, snapshot_extra=None, immediate=False, cohort_programmes=None):
    """Capture one lifecycle state for a batch after a single defaults/update flush. An entry may carry a fourth item:
    snapshot fields of its own, added to `snapshot_extra`."""
    own = [entry[3] if len(entry) > 3 else None for entry in entries]
    entries = [tuple(entry[:3]) for entry in entries]
    # Content has its own row revisions. Advancing the shared counter would invalidate saved rota checks.
    written = None
    if not (entries and all(isinstance(row, m.DepartmentContent) for _, row, _ in entries)):
        advance = (update(m.Department).where(m.Department.id == actor.department_id)
                   .values(catalogue_revision=m.Department.catalogue_revision + 1).execution_options(autoflush=False))
        # Department DML clears the projection. Only this single-row increment has a known replacement.
        cache = db.info.get('_tx_dept_revisions')
        rows = cache.get(getattr(actor, 'organisation_id', None)) if cache else None
        if RULE_PROVENANCE_WRITER and (snapshot_extra or {}).get("approval_transition") is True:
            written = db.execute(advance.returning(m.Department.catalogue_revision)).scalar_one()
        else:
            result = db.execute(advance)
            if rows and result.rowcount != 1:
                rows = None
        if rows:
            cache[actor.organisation_id] = tuple(
                (ident, revision, written if written is not None else catalogue + 1)
                if ident == actor.department_id else (ident, revision, catalogue)
                for ident, revision, catalogue in rows)
    if written is not None:
        # An approval's place in the department's order of writes: the counter this write advanced (writes to a
        # department take turns on it, whatever the clock says) and its position in the write (policies
        # .superseded_versions orders approvals by it).
        extras = [{**snapshot_extra, "approval_order": [written, position]} for position in range(len(entries))]
    else:
        extras = [snapshot_extra] * len(entries)
    extras = [{**(extra or {}), **mine} if mine else extra for extra, mine in zip(extras, own)]
    if not RULE_PROVENANCE_WRITER:
        extras = [{key: value for key, value in extra.items() if key not in RULE_PROVENANCE_FIELDS} if extra else extra
                  for extra in extras]
    bulk = db.info.get("bulk")
    if not bulk or immediate:
        db.flush()
    cohort_ids = {row.cohort_id for kind, row, _ in entries if kind == "rotations"}
    programmes = dict(cohort_programmes or {})
    missing_cohorts = cohort_ids - programmes.keys()
    if missing_cohorts:
        programmes.update(db.execute(select(m.Cohort.id, m.Cohort.programme_id).where(
            m.Cohort.id.in_(missing_cohorts))).all())
    if bulk and not immediate:
        for (kind, row, reason), extra in zip(entries, extras):
            if inspect(row).pending:
                materialise_defaults(row)
            if row.id is None:
                row.id = m.uid()
            if row.revision is None:
                row.revision = 1
            bulk["history"].append((kind, row, reason, {**_history_snapshot(row),
                **({"programme_id": programmes[row.cohort_id]} if kind == "rotations" else {}), **(extra or {})}))
        return
    db.add_all([m.DefinitionHistory(department_id=actor.department_id, kind=kind,
        object_id=row.id, object_revision=row.revision, snapshot={**_history_snapshot(row),
            **({"programme_id": programmes[row.cohort_id]} if kind == "rotations" else {}), **(extra or {})},
        actor_id=actor.identity_id, reason=reason, batch_id=(bulk or {}).get("batch_id"))
        for (kind, row, reason), extra in zip(entries, extras)])


def _history_snapshot(row):
    return record(row, exclude=TYPED_LEAVE_TEXT if isinstance(row, m.Availability) else ())


def history_version(db, actor, kind, object_id, revision=None):
    """Read persisted, pending or queued lifecycle evidence without draining a batch's rollback-aware queue."""
    query = select(m.DefinitionHistory).where(m.DefinitionHistory.department_id == actor.department_id,
        m.DefinitionHistory.kind == kind, m.DefinitionHistory.object_id == object_id)
    if revision is not None:
        query = query.where(m.DefinitionHistory.object_revision == revision)
    stored = db.scalar(query.order_by(m.DefinitionHistory.object_revision.desc()).limit(1))
    versions = [row for row in db.new if isinstance(row, m.DefinitionHistory)
        and row.department_id == actor.department_id and row.kind == kind and row.object_id == object_id
        and (revision is None or row.object_revision == revision)]
    if stored is not None:
        versions.append(stored)
    for queued_kind, row, reason, snapshot in db.info.get("bulk", {}).get("history", []):
        if queued_kind == kind and row.id == object_id and row.department_id == actor.department_id and (
                revision is None or snapshot["revision"] == revision):
            versions.append(SimpleNamespace(snapshot=snapshot, reason=reason, object_revision=snapshot["revision"]))
    return max(versions, key=lambda version: version.object_revision, default=None)


def materialise_defaults(row):
    """A deferred flush must still expose the same IDs/defaults as a single command's reply and history."""
    columns = inspect(row).mapper.columns
    context = SimpleNamespace(get_current_parameters=lambda: {column.key: getattr(row, column.key) for column in columns})
    for column in columns:
        if getattr(row, column.key) is None and column.default is not None:
            default = column.default
            setattr(row, column.key, default.arg(context) if default.is_callable else deepcopy(default.arg))


UNDO_GRACE_SECONDS = 10


def supersede_outbox(db, actor, keys, *, prefixes=(), states=("queued", "retry")):
    """An inverse can cancel only undispatched events, retaining their outbox evidence."""
    keys = {keys} if isinstance(keys, str) else set(keys)
    with db.no_autoflush:
        stored = list(db.scalars(select(m.Outbox).where(m.Outbox.department_id == actor.department_id,
            or_(m.Outbox.event_key.in_(keys), *(m.Outbox.event_key.startswith(prefix) for prefix in prefixes)),
            m.Outbox.state.in_(states)))) if keys or prefixes else []
    rows = [row for row in [*stored, *db.new] if isinstance(row, m.Outbox)
        and row.department_id == actor.department_id and row.state in (None, *states)
        and (row.event_key in keys or row.event_key.startswith(tuple(prefixes)))]
    for row in rows:
        row.state = "superseded"
    return bool(rows)


def outbox(db, actor, key, kind, payload, at=None, *, undoable=False, undo_of=()):
    """Hold reversible notifications briefly; an explicit inverse retracts the undispatched original."""
    if payload.get('workspace_id'):
        from .workspace_access import access_record
        workspace = db.get(m.Workspace, payload['workspace_id'])
        if workspace is not None and access_record(db, workspace)['visibility'] == 'private':
            return False
    if undo_of and supersede_outbox(db, actor, undo_of):
        return False
    moment = m.now()
    due = at or moment
    if undoable or kind == "request":
        due = max(due, moment + timedelta(seconds=UNDO_GRACE_SECONDS))
    event = m.Outbox(department_id=actor.department_id, event_key=key, kind=kind,
        payload={**payload, "actor_id": actor.identity_id}, next_attempt_at=due)
    db.add(event)
    return event


def range_overlaps(a, b, c, d):
    return (d is None or a < d) and (b is None or c < b)
