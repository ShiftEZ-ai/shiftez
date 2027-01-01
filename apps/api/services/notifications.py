"""Opening inbox items and explicitly acknowledging required messages are separate commands."""
from collections import defaultdict
from contextvars import ContextVar
from datetime import datetime

from sqlalchemy import and_, case, func, or_, select, update
from apps.api import models as m
from apps.api.errors import require
from apps.api.serialization import json_value, record
from packages.contracts import schemas as s
from . import audiences, duty_reminders, event_delivery, former_staff, published_cover_alerts
from .common import expected


def _scope(db, actor):
    from .cover import notice_scope
    from .notification_audience import notice_sources, source_visibility, valid_notice_source
    content_id = m.Outbox.payload["content_id"].as_string()
    event_id = m.Outbox.payload["event_id"].as_string()
    _, occurrence_id = notice_sources(m.Notification, m.Outbox)
    roles = getattr(actor, 'roles', None)
    coordinator_only = (
        m.Outbox.kind.not_in(('generation_finished', published_cover_alerts.KIND)),
        ~((m.Outbox.kind == 'review') & (m.Outbox.payload['action'].as_string().in_(
            ('published_limit_missed', 'no_eligible_approver')))),
    ) if (roles is not None and 'coordinator' not in roles) else ()
    person = getattr(actor, 'person_id', None)
    own_reminder = (m.Outbox.payload['person_id'].as_string() == person
                    if person and roles and 'staff' in roles else False)
    # Legacy announcement envelopes without a source ID must still fail closed.
    return (m.Notification.identity_id == actor.identity_id, m.Outbox.department_id == actor.department_id,
        valid_notice_source(db, m.Notification, m.Outbox), notice_scope(db, actor),
        ((m.Outbox.kind != "announcement") & content_id.is_(None))
            | source_visibility(db, actor, m.DepartmentContent, content_id),
        ((m.Outbox.kind != "event") & event_id.is_(None))
            | source_visibility(db, actor, m.Event, event_id),
        ((m.Outbox.kind != "event") & occurrence_id.is_(None))
            | source_visibility(db, actor, m.EventOccurrence, occurrence_id),
        (m.Outbox.kind != duty_reminders.KIND) | own_reminder,
        *coordinator_only)


# The kinds the calling tab can project safely, from NOTICE_KINDS_HEADER (set per request by the API middleware).
# Outside a request (the worker) it is empty: the predecessor view.
NOTICE_KINDS: ContextVar[frozenset] = ContextVar('notice_kinds', default=frozenset())


def asks_answer(payload, identity_id):
    """Whether this notice is the one that asks this sign-in to confirm the answer to its open swap offer."""
    return payload.get("answer_identity_id") is not None and payload["answer_identity_id"] == identity_id


def answer_due(db, event, identity_id):
    """False for that notice while its swap does not wait for this sign-in (swaps.open_answers). The Inbox (shown), a push
    and an email ask the same."""
    from .swaps import open_answers
    return not asks_answer(event.payload, identity_id) or event.payload.get("swap_id") in open_answers(
        db, event.department_id, identity_id)


def shown(db, actor, notice_kinds=None):
    """A predecessor tab would put an Inbox row's text on a lock screen unchecked, so it never receives a kind it
    cannot project safely. Current tabs name such kinds in NOTICE_KINDS_HEADER. Every list, count, badge and
    mark-all-read a tab sees uses this one filter, so they agree; ownership checks by ID ignore it.

    A notice that asks for a step which is done, or no longer possible, is not listed either (answer_due)."""
    from .swaps import open_answers
    kinds = NOTICE_KINDS.get() if notice_kinds is None else notice_kinds
    asked, swap = (m.Outbox.payload[key].as_string() for key in ("answer_identity_id", "swap_id"))
    due = or_(asked.is_(None), asked != m.Notification.identity_id,
              swap.in_(open_answers(db, actor.department_id, actor.identity_id)))
    return (due, *(() if duty_reminders.KIND in kinds else (m.Outbox.kind != duty_reminders.KIND,)))


def notice_kinds(header):
    return frozenset(part.strip() for part in (header or '').split(',') if part.strip())


def _kind():
    return case((m.Outbox.payload["request_id"].as_string().is_not(None), "request"), else_=m.Outbox.kind)


def with_pairs(db, items):
    """Name the reader's own supervisor and trainees on each of their changed duties, as they are called today."""
    def ids(duty):
        return [pid for pid in (duty.get('supervisor_person_id'), *duty.get('trainee_person_ids', ())) if pid]
    wanted = {pid for item in items for side in (item['duty_changes'] or {}).values() for duty in side for pid in ids(duty)}
    if not wanted:
        return
    names = dict(db.execute(select(m.Person.id, m.Person.display_name).where(m.Person.id.in_(wanted))).all())

    def named(duty):
        supervisor, trainees = duty.get('supervisor_person_id'), duty.get('trainee_person_ids')
        return {**duty, **({'supervisor': names.get(supervisor)} if supervisor else {}),
                **({'trainees': [names[pid] for pid in trainees if pid in names]} if trainees else {})}
    for item in items:
        if item['duty_changes']:
            item['duty_changes'] = {side: [named(duty) if ids(duty) else duty for duty in rows]
                                    for side, rows in item['duty_changes'].items()}


def _revision_guard(model, pairs, *, chunk_size=250):
    """Build compact index-friendly `(revision = r AND id IN (...))` predicates for optimistic locking."""
    by_rev = defaultdict(list)
    for ident, rev in pairs:
        by_rev[rev].append(ident)
    clauses = []
    for rev, ids in by_rev.items():
        for start in range(0, len(ids), chunk_size):
            clauses.append(and_(model.revision == rev, model.id.in_(ids[start:start + chunk_size])))
    return or_(*clauses)


def _requests(db, actor, payloads):
    """{notification id: the days and state of its request}, under the visibility Requests has for this reader now. Whoever
    can no longer open it, or whose request belongs to a person whose details were removed, keeps the stored words alone."""
    from .audit_log import erased_people
    from .availability import REQUEST_STAGE, decision_scope, request_read_scope
    R = m.RequestRecord
    wanted = {note: payload['request_id'] for note, payload in payloads.items() if payload.get('request_id')}
    if not wanted or not actor.permits('staff', 'coordinator', 'approver', 'programme_lead'):
        return {}
    found = {
        req_id: (person_id, kind, start, end, status, bool(decide))
        for req_id, person_id, kind, start, end, status, decide in db.execute(
            select(R.id, R.person_id, R.kind, R.start, R.end, R.status,
                   and_(R.status == 'submitted', decision_scope(db, actor, R))).where(
                R.id.in_(set(wanted.values())), R.department_id == actor.department_id, request_read_scope(db, actor)))
    }
    people = {row[0] for row in found.values()}
    erased = set(db.scalars(erased_people(actor.organisation_id, people))) if people else set()
    result = {}
    for note, request_id in wanted.items():
        entry = found.get(request_id)
        if entry is None or entry[0] in erased:
            continue
        _, kind, start, end, status, decide = entry
        # An absence report's own words hold its duty; an overtime offer is a choice of dates.
        spans = kind not in ('absence_report', 'overtime_availability')
        result[note] = {'start': json_value(start) if spans else None, 'end': json_value(end) if spans else None,
                        'stage': REQUEST_STAGE.get(status, status), 'decide': decide,
                        'sent': payloads[note].get('request_status', 'submitted') == 'submitted'}
    return result


def _rows(db, actor, *filters, limit=100, offset=0, scope=None):
    N, O = m.Notification, m.Outbox
    active_scope = _scope(db, actor) if scope is None else scope
    rows = db.execute(select(N, _kind(), O.payload, m.DepartmentContent.importance,
        m.EventOccurrence.data, m.EventOccurrence.cancelled, m.AnnouncementReceipt.acknowledged_at,
        m.SwapRequest.proposer_person_id, m.SwapRequest.recipient_person_id, m.SwapRequest.kind.label("swap_kind"),
        O.event_key, m.RequestRecord.person_id.label("request_person_id"), m.Identity.person_id.label("actor_person_id"))
        .join(O, O.id == N.outbox_id)
        .outerjoin(m.RequestRecord, m.RequestRecord.id == O.payload["request_id"].as_string())
        .outerjoin(m.Identity, m.Identity.id == O.payload["actor_id"].as_string())
        .outerjoin(m.SwapRequest, m.SwapRequest.id == O.payload["swap_id"].as_string())
        .outerjoin(m.EventOccurrence, (N.source_kind == "event") & (m.EventOccurrence.id == N.source_id))
        .outerjoin(m.DepartmentContent, (N.source_kind == "department_content")
            & (m.DepartmentContent.id == N.source_id) & (m.DepartmentContent.kind == "announcement"))
        .outerjoin(m.AnnouncementReceipt, ((m.AnnouncementReceipt.content_id == m.DepartmentContent.id)
            | (m.AnnouncementReceipt.event_occurrence_id == m.EventOccurrence.id))
            & (m.AnnouncementReceipt.identity_id == N.identity_id))
        .where(*active_scope, *filters).order_by(N.created_at.desc(), N.seq.desc()).limit(limit).offset(offset)).all()
    if not rows:
        return []
    about_duty = lambda kind, payload: kind == published_cover_alerts.KIND or (payload or {}).get("notice") == "ended_earlier"
    cover_refs = {published_cover_alerts.duty_reference(payload) for _, kind, payload, *_ in rows if about_duty(kind, payload)}
    cover_links = {}
    if cover_refs:
        from .notification_audience import source_visibility
        duties = published_cover_alerts.current_duties(db, actor.department_id, cover_refs,
            publication_visible=source_visibility(db, actor, m.Publication))
        cover_links = {ref: duty.link() for ref, duty in duties.items()}
    reminder_duties = duty_reminders.resolve(db, actor.department_id,
        {note.id: payload for note, kind, payload, *_ in rows if kind == duty_reminders.KIND}, viewer=actor)
    rule_policy_ids = {(payload or {}).get("policy_id") for _, kind, payload, *_ in rows
                       if kind == "rule" and (payload or {}).get("policy_id")}
    rule_policies = (dict(db.execute(select(m.Policy.id, m.Policy.name).where(
        m.Policy.department_id == actor.department_id, m.Policy.id.in_(rule_policy_ids))).all())
        if rule_policy_ids and actor.permits("admin", "coordinator", "approver") else {})
    links = ("workspace_id", "publication_id", "request_id", "swap_id", "feedback_report_id", "event_id", "staged_id")
    from .notification_names import current_labels
    from .swaps import stored_audience_reason
    labels = current_labels(db, rows, actor.person_id)
    requests = _requests(db, actor, {row.id: payload or {} for row, kind, payload, *_ in rows if kind == 'request'})
    result = [{**record(row), "kind": kind,
        **({"message": stored_audience_reason(row.message)}
           if kind == "swap" and payload.get("notice") == "no_recipients" else {}),
        **labels.get(row.id, {}),
        "request": requests.get(row.id),
        "acknowledged_at": json_value(acknowledged_at if row.source_kind in {"department_content", "event"}
                                      else row.acknowledged_at),
        "acknowledgement_required": importance == "must_acknowledge" or bool(
            data and not cancelled and data.get("type", {}).get("attendance") == "must_acknowledge"),
        'replace_action': (payload or {}).get('replace_action') if actor.permits('coordinator') else None,
        'duty_changes': ((payload or {}).get('person_changes') or {}).get(actor.person_id),
        'published_impact': {'count': payload['count'], 'sessions': payload.get('sessions', [])}
            if kind == 'credential_impact' and actor.permits('coordinator', 'approver', 'credentialer') else None,
        "link": (reminder_duties[row.id].link() if row.id in reminder_duties else {}) if kind == duty_reminders.KIND
            else cover_links.get(published_cover_alerts.duty_reference(payload), {})
            if about_duty(kind, payload) else {"cover_call_id": payload["cover_call_id"]}
            if kind in ("cover_offer", "cover_review") else {
                **{key: (payload or {}).get(key) for key in links if (payload or {}).get(key)
                   and not (key == "swap_id" and (payload or {}).get("open_offer_step")
                       and not ((payload or {}).get("open_offer_step") == "taken" and actor.person_id is not None
                                and actor.person_id in {proposer, recipient}))},
                **({"blocked_step": payload["blocked_step"]}
                   if kind == "review" and payload.get("action") == "no_eligible_approver" else {}),
                **({"policy_id": (payload or {}).get("policy_id"),
                    **({"policy_name": rule_policies[(payload or {}).get("policy_id")]}
                       if rule_policies[(payload or {}).get("policy_id")] else {})}
                   if kind == "rule" and (payload or {}).get("policy_id") in rule_policies else {})}}
        for row, kind, payload, importance, data, cancelled, acknowledged_at, proposer, recipient, *_ in rows]
    with_pairs(db, result)
    # The historical link stays as issued. Only the Replace button follows a still-approved duty.
    actionable = [item for item in result if item['replace_action']]
    if actionable:
        from .published_changes import current_absence_replacements
        ids = {item['link'].get('request_id') for item in actionable}
        actions = current_absence_replacements(db, actor, ids)
        for item in actionable:
            item['replace_action'] = actions.get(item['link'].get('request_id'))
    # Titles stored before SW3-C-07 named both swappers for every recipient; the swap row says who may keep them.
    from .common import SWAP_SUFFIX, may_name_swap, neutral_notification_title, neutral_rota_names
    named = [item for item in result if item["kind"] == "publication" and SWAP_SUFFIX in (item["title"] or "")]
    ids = {item["link"].get("publication_id") for item in named} - {None}
    sources = db.execute(select(m.Publication.id, m.Workspace.id, m.Workspace.name,
        m.SwapRequest.proposer_person_id, m.SwapRequest.recipient_person_id)
        .select_from(m.Publication)
        .join(m.Workspace, (m.Workspace.id == m.Publication.workspace_id) & (m.Workspace.department_id == m.Publication.department_id))
        .outerjoin(m.SwapRequest, (m.SwapRequest.workspace_id == m.Workspace.id) & (m.SwapRequest.department_id == m.Workspace.department_id))
        .where(m.Publication.id.in_(ids), m.Publication.department_id == actor.department_id)).all() if ids else []
    swappers = {pid: {a, b} for pid, _, _, a, b in sources if a}
    names = neutral_rota_names(db, {wid: name for _, wid, name, _, _ in sources})
    own = {pid: names[wid] for pid, wid, *_ in sources}
    left = former_staff.left(db, set().union(*swappers.values()) - {None}) if swappers else {}
    for item in named:
        pair = swappers.get(item["link"].get("publication_id"), set())
        if pair & left.keys() or not may_name_swap(actor.roles, actor.person_id, pair):
            item["title"] = neutral_notification_title(item["title"], own.get(item["link"].get("publication_id")))
    return result


def unread_snapshot(db, actor, *, kinds=None, scope=None, listed=None):
    active_scope = _scope(db, actor) if scope is None else scope
    active_listed = shown(db, actor, kinds) if listed is None else listed
    count, revision = db.execute(select(func.count().filter(m.Notification.read_at.is_(None)),
        func.coalesce(func.sum(m.Notification.revision), 0) + func.count()).select_from(m.Notification).join(m.Outbox)
        .where(*active_scope, *active_listed)).one()
    return {'count': count, 'revision': revision, 'scope': 'department', 'department_id': actor.department_id}


def unread_total(db, actor, *, scope=None, listed=None):
    return unread_snapshot(db, actor, scope=scope, listed=listed)['count']


def list_all(db, actor, *, limit=100, offset=0, unread=False, kind=None, search="", search_options=None,
             kinds=None):
    filters = []
    if unread:
        filters.append(m.Notification.read_at.is_(None))
    if kind:
        filters.append(_kind() == kind)
    if search_options is not None:
        from .search import predicate
        filters.append(predicate(db, actor, 'notifications', search, search_options))
    elif search:
        filters.append(m.Notification.title.icontains(search, autoescape=True)
                       | m.Notification.message.icontains(search, autoescape=True))
    scope = _scope(db, actor)
    listed = shown(db, actor, kinds)
    total, unread_count = db.execute(select(func.count().filter(*filters),
        func.count().filter(m.Notification.read_at.is_(None))).select_from(m.Notification)
        .join(m.Outbox).where(*scope, *listed)).one()
    items = ([] if total == 0 or offset >= total
             else _rows(db, actor, *filters, *listed, limit=limit, offset=offset, scope=scope))
    return {"notifications": items,
            "total": total, "unread_total": unread_count, "limit": limit, "offset": offset,
            "has_more": offset + limit < total}


def command(db, actor, value):
    if value.kind == "notification.unack":
        return unack(db, actor, s.NotificationUnack.model_validate(value.payload))
    schema = s.Decision if value.kind == "notification.acknowledge" else s.NotificationRead
    schema.model_validate(value.payload)
    N, R = m.Notification, m.AnnouncementReceipt
    receipt_sources = ("department_content", "event")
    scope = _scope(db, actor)
    owned = select(N.id).join(m.Outbox, m.Outbox.id == N.outbox_id).where(*scope)
    at = m.now()
    if value.kind == "notification.ack_all":
        # Mark all as read covers what this tab lists: a predecessor tab never reads a reminder it was not shown.
        listed = shown(db, actor)
        owned_cte = (
            select(N.id, N.source_kind, N.source_id)
            .join(m.Outbox, m.Outbox.id == N.outbox_id)
            .where(*scope, *listed)
            .cte("owned_ack_all")
        )
        routine = N.source_kind.is_(None) | N.source_kind.not_in(receipt_sources)
        previous = [dict(row) for row in db.execute(select(N.id, N.read_at, N.acknowledged_at, N.revision)
            .where(N.id.in_(select(owned_cte.c.id)), N.read_at.is_(None) | (routine & N.acknowledged_at.is_(None)))
            .order_by(N.id).limit(s.NOTIFICATION_UNDO_LIMIT + 1)).mappings()]
        require(len(previous) <= s.NOTIFICATION_UNDO_LIMIT, "NOTIFICATION_UNDO_LIMIT",
                f"Mark all as read supports up to {s.NOTIFICATION_UNDO_LIMIT:,} changed notifications at once", 409)
        sources = select(owned_cte.c.source_id).where(owned_cte.c.source_kind == "department_content")
        events = select(owned_cte.c.source_id).where(owned_cte.c.source_kind == "event")
        receipts = [dict(row) for row in db.execute(select(R.id, R.revision).where(
            R.identity_id == actor.identity_id, R.content_id.in_(sources) | R.event_occurrence_id.in_(events),
            R.read_at.is_(None)).limit(s.NOTIFICATION_UNDO_LIMIT + 1)).mappings()]
        require(len(receipts) <= s.NOTIFICATION_UNDO_LIMIT, "NOTIFICATION_UNDO_LIMIT",
                f"Mark all as read supports up to {s.NOTIFICATION_UNDO_LIMIT:,} changed receipts at once", 409)
        # Exactly the selected set changes, at the revisions read, or nothing does.
        if receipts:
            receipt_guard = _revision_guard(R, ((row["id"], row["revision"]) for row in receipts))
            changed_receipts = db.execute(update(R).where(receipt_guard, R.read_at.is_(None))
                                          .values(read_at=at, revision=R.revision + 1)).rowcount
            require(changed_receipts == len(receipts), "STALE_REVISION",
                    "Another session changed this record; reload and reconcile", 409)
        changed = 0
        if previous:
            notice_guard = _revision_guard(N, ((row["id"], row["revision"]) for row in previous))
            changed = db.execute(update(N).where(notice_guard,
                N.read_at.is_(None) | (routine & N.acknowledged_at.is_(None))).values(
                    read_at=func.coalesce(N.read_at, at),
                    acknowledged_at=case((routine, func.coalesce(N.acknowledged_at, at)), else_=N.acknowledged_at),
                    revision=N.revision + 1)).rowcount
            require(changed == len(previous), "STALE_REVISION",
                    "Another session changed this record; reload and reconcile", 409)
        # Keep the old reply key for existing callers; it now counts items marked read.
        ids = [row["id"] for row in previous]
        return {"acknowledged": changed, "read": changed, "notification_ids": ids,
                "previous_notifications": previous, "previous_receipts": receipts,
                "unread_total": unread_total(db, actor, scope=scope, listed=listed),
                "undo": {"kind": "notification.unack", "payload": {"notification_ids": ids,
                    "undo_of": db.info["receipt_id"], "reason": "Undo mark all as read"}} if ids or receipts else None}
    note = db.scalar(select(N).where(N.id.in_(owned), N.id == value.target_id))
    receipt = None
    acknowledging = value.kind == "notification.acknowledge"
    if note is None and value.kind == "notification.acknowledge":
        receipt = db.scalar(select(R).join(m.DepartmentContent, m.DepartmentContent.id == R.content_id).where(
            R.id == value.target_id, R.identity_id == actor.identity_id,
            m.DepartmentContent.department_id == actor.department_id))
    if note is None and receipt is None:
        receipt = db.scalar(select(R).join(m.EventOccurrence, m.EventOccurrence.id == R.event_occurrence_id).where(
            R.id == value.target_id, R.identity_id == actor.identity_id,
            m.EventOccurrence.department_id == actor.department_id))
    occurrence = None
    if note is None and receipt is None:
        occurrence = db.scalar(select(m.EventOccurrence).where(m.EventOccurrence.id == value.target_id,
            m.EventOccurrence.department_id == actor.department_id))
        require(occurrence is not None and audiences.reaches(db, actor, occurrence.data.get("audience"),
                event_delivery.local_day(db, occurrence)), "NOT_FOUND", "Notification not found", 404)
    expected(note if note is not None else receipt if receipt is not None else occurrence, value.expected_revision)
    if note is not None and note.source_kind == "department_content":
        receipt = db.scalar(select(R).where(R.content_id == note.source_id, R.identity_id == actor.identity_id))
    elif note is not None and note.source_kind == "event":
        receipt = db.scalar(select(R).where(R.event_occurrence_id == note.source_id, R.identity_id == actor.identity_id))
    occurrence_id = receipt.event_occurrence_id if receipt is not None else (
        note.source_id if note is not None and note.source_kind == "event" else None)
    if occurrence is not None:
        occurrence_id = occurrence.id
    if occurrence_id:
        if occurrence is None:
            occurrence = db.get(m.EventOccurrence, occurrence_id)
            if acknowledging or note is None or receipt is None:
                require(occurrence is not None and occurrence.department_id == actor.department_id
                        and audiences.reaches(db, actor, occurrence.data.get("audience"), event_delivery.local_day(db, occurrence)),
                        "NOT_FOUND", "Notification not found", 404)
        if acknowledging:
            require(not occurrence.cancelled and occurrence.data.get("type", {}).get("attendance") == "must_acknowledge",
                    "ACKNOWLEDGEMENT_NOT_REQUIRED", "This notification does not require acknowledgement", 409)
        if receipt is None:
            event_delivery.sync_receipts(db, occurrence, identity_id=actor.identity_id)
            receipt = db.scalar(select(R).where(R.event_occurrence_id == occurrence_id, R.identity_id == actor.identity_id))
            require(receipt is not None, "NOT_FOUND", "Notification not found", 404)
    elif acknowledging:
        content_id = receipt.content_id if receipt is not None else (note.source_id if note is not None else None)
        content = db.get(m.DepartmentContent, content_id) if content_id else None
        required = content is not None and content.department_id == actor.department_id and content.importance == "must_acknowledge"
        require(required, "ACKNOWLEDGEMENT_NOT_REQUIRED", "This notification does not require acknowledgement", 409)
    sibling_rows = []
    if receipt is not None:
        source_kind = "event" if receipt.event_occurrence_id else "department_content"
        source_id = receipt.event_occurrence_id or receipt.content_id
        sibling_rows = list(db.execute(select(N.id, N.revision, N.read_at, N.acknowledged_at).where(
            N.id.in_(owned), N.source_kind == source_kind, N.source_id == source_id)))
    for row, model in ((note, N), (receipt, R)):
        if row is None:
            continue
        # Routine reads also populate legacy acknowledged_at; announcement/event acknowledgement stays explicit.
        acknowledge_row = acknowledging or (row is note and note.source_kind not in receipt_sources)
        changed = row.read_at is None or (acknowledge_row and row.acknowledged_at is None)
        if changed:
            values = {"read_at": row.read_at or at, "revision": row.revision + 1}
            if acknowledge_row:
                values["acknowledged_at"] = row.acknowledged_at or at
            changed_row = db.execute(update(model).where(model.id == row.id, model.revision == row.revision)
                                     .values(**values)).rowcount
            require(changed_row == 1, "STALE_REVISION", "Another session changed this record; reload and reconcile", 409)
            db.expire(row)
    if receipt is not None:
        # All reminders point to the same receipt; reading/acknowledging one updates its siblings in a set.
        values = {"read_at": func.coalesce(N.read_at, receipt.read_at), "revision": N.revision + 1}
        pending = N.read_at.is_(None)
        if acknowledging:
            values["acknowledged_at"] = func.coalesce(N.acknowledged_at, receipt.acknowledged_at)
            pending = pending | N.acknowledged_at.is_(None)
        pending_siblings = [row for row in sibling_rows if row.id != getattr(note, "id", None)
                            and (row.read_at is None or (acknowledging and row.acknowledged_at is None))]
        if pending_siblings:
            sibling_guard = _revision_guard(N, ((row.id, row.revision) for row in pending_siblings))
            changed_siblings = db.execute(update(N).where(sibling_guard, pending).values(**values)).rowcount
            require(changed_siblings == len(pending_siblings), "STALE_REVISION",
                    "Another session changed this record; reload and reconcile", 409)
    db.flush()
    projected = _rows(db, actor, N.id == note.id, scope=scope) if note is not None else []
    return {**({"notification": projected[0]} if projected else {}),
            **({"receipt": record(receipt)} if receipt is not None else {}),
            "notifications": projected,
            "unread_total": unread_total(db, actor, scope=scope)}


def read_command_result(db, actor, result):
    note = result.get('notification')
    if not isinstance(note, dict) or not note.get('id'):
        return result
    projected = _rows(db, actor, m.Notification.id == note['id'])
    if not projected:
        return {**{key: value for key, value in result.items() if key != 'notification'}, 'notifications': []}
    [row] = projected
    # Keep the original read and acknowledgement outcome while applying current visibility.
    original = next((item for item in (result.get('notifications') or ()) if item.get('id') == note['id']), note)
    row.update({key: original[key] for key in ('revision', 'read_at', 'acknowledged_at') if key in original})
    return {**result, 'notification': row, 'notifications': projected}


def unack(db, actor, value):
    source = db.scalar(select(m.CommandReceipt).where(m.CommandReceipt.id == value.undo_of,
        m.CommandReceipt.department_id == actor.department_id, m.CommandReceipt.actor_id == actor.identity_id,
        m.CommandReceipt.command_kind == "notification.ack_all"))
    require(source is not None, "NOT_FOUND", "Mark-all-read command not found", 404)
    previous = source.result.get("previous_notifications", [])
    require(set(value.notification_ids) == {row["id"] for row in previous}, "NOTIFICATION_UNDO_MISMATCH",
            "Undo must restore the notifications changed by this command", 409)
    # A fresh idempotency key must not reapply an old Undo after the inbox was read again.
    undone = db.scalar(select(m.CommandReceipt.id).where(m.CommandReceipt.department_id == actor.department_id,
        m.CommandReceipt.actor_id == actor.identity_id, m.CommandReceipt.command_kind == "notification.unack",
        m.CommandReceipt.result["undo_of"].as_string() == source.id).limit(1))
    if undone:
        return {"undo_of": source.id, "notification_ids": [], "unread": 0, "unread_total": unread_total(db, actor)}
    N, R = m.Notification, m.AnnouncementReceipt
    scope = _scope(db, actor)
    notes = dict(db.execute(select(N.id, N.revision).join(m.Outbox).where(
        *scope, N.id.in_(value.notification_ids))).all()) if value.notification_ids else {}
    receipt_before = source.result.get("previous_receipts", [])
    receipt_ids = [item["id"] for item in receipt_before]
    receipts = dict(db.execute(select(R.id, R.revision).where(
        R.identity_id == actor.identity_id, R.id.in_(receipt_ids))).all()) if receipt_ids else {}
    require(len(notes) == len(previous) and len(receipts) == len(receipt_before),
            "NOT_FOUND", "Notification not found", 404)
    for before, revisions in ((previous, notes), (receipt_before, receipts)):
        for item in before:
            require(revisions[item["id"]] == item["revision"] + 1, "STALE_REVISION",
                    "Another session changed this record; reload and reconcile", 409)
    grouped_notes = defaultdict(list)
    for item in previous:
        grouped_notes[(item["read_at"], item["acknowledged_at"])].append((item["id"], item["revision"] + 1))
    varied_notes = []
    for (read_at_raw, ack_at_raw), pairs in grouped_notes.items():
        if len(pairs) == 1:
            ident, next_rev = pairs[0]
            varied_notes.append((ident, next_rev, read_at_raw, ack_at_raw))
            continue
        read_at_val = datetime.fromisoformat(read_at_raw) if read_at_raw else None
        ack_at_val = datetime.fromisoformat(ack_at_raw) if ack_at_raw else None
        for start in range(0, len(pairs), 250):
            chunk = pairs[start:start + 250]
            restored = db.execute(
                update(N).where(_revision_guard(N, chunk)).values(
                    read_at=read_at_val, acknowledged_at=ack_at_val, revision=N.revision + 1,
                )
            ).rowcount
            require(restored == len(chunk), "STALE_REVISION",
                    "Another session changed this record; reload and reconcile", 409)
    for start in range(0, len(varied_notes), 100):
        chunk = varied_notes[start:start + 100]
        read_cases = [(N.id == ident, datetime.fromisoformat(r_raw) if r_raw else None)
                      for ident, _, r_raw, _ in chunk]
        ack_cases = [(N.id == ident, datetime.fromisoformat(a_raw) if a_raw else None)
                     for ident, _, _, a_raw in chunk]
        restored = db.execute(
            update(N).where(_revision_guard(N, [(ident, rev) for ident, rev, _, _ in chunk])).values(
                read_at=case(*read_cases, else_=N.read_at),
                acknowledged_at=case(*ack_cases, else_=N.acknowledged_at),
                revision=N.revision + 1,
            )
        ).rowcount
        require(restored == len(chunk), "STALE_REVISION",
                "Another session changed this record; reload and reconcile", 409)
    if receipt_before:
        receipt_pairs = [(item["id"], item["revision"] + 1) for item in receipt_before]
        for start in range(0, len(receipt_pairs), 250):
            chunk = receipt_pairs[start:start + 250]
            restored = db.execute(
                update(R).where(_revision_guard(R, chunk), R.identity_id == actor.identity_id)
                .values(read_at=None, revision=R.revision + 1)
            ).rowcount
            require(restored == len(chunk), "STALE_REVISION",
                    "Another session changed this record; reload and reconcile", 409)
    return {"undo_of": source.id, "notification_ids": value.notification_ids,
            "unread": sum(item["read_at"] is None for item in previous),
            "unread_total": unread_total(db, actor, scope=scope)}
