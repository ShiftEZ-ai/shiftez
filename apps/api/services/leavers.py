"""Leavers: remove a former staff member's personal details once they have left (command person.anonymise, admins).

Scrubs what identifies or describes the person: the Directory fields (name, title, work email, phones, staff number, section,
short code, tags, colour), their stored contact values of every type in every department with any personal visibility
choice, copied email delivery addresses, private reasons, source references and notes on their leave, requests, patterns
and wishes, the notes and document references on their absence reports (unless the organisation setting
clear_leaver_absence_notes is off), their calendar feeds, and their sign-in (display name, e-mail, username freed, sign-in
service entry removed, sessions and agent grants ended). Rows of stored imports that were applied to the person are
emptied too: the whole row of a staff sheet with the earlier values kept for its Undo, and the person and note cells of a
session sheet.
Kept on purpose: the dates and kinds of their leave and absences, the person record itself (rotas, fairness and history
still point at it, now as "Former staff member <id>"), the emptied contact rows (change history and saved Undo steps
name them by id and revision), and immutable evidence by design: publications, captured draft baselines, the audit log,
command receipts and definition history, including earlier contact values, keep what they recorded, except accidentally
retained private leave reasons are removed from availability history. The private reason and the source reference of a leave
are never written to them (serialization.TYPED_LEAVE_TEXT). An import row without a recorded person stays as
uploaded. Unapplied staged payloads involving the person are cleared. The change is audited; old values are not copied
anywhere. Later writes cannot fill the contact values again (contacts.refuse_refill).
"""
from sqlalchemy import and_, func, inspect, or_, select
from sqlalchemy.orm import undefer
from packages.contracts import schemas as s
from packages.domain.time import aware
from apps.api import models as m
from apps.api.auth import person_access, require_role, revoke_session, session_active, session_activity_state, session_event, session_people
from apps.api.errors import require
from apps.api.identity_store import store_for
from apps.api.serialization import record
from .accounts import lock_link_account, written
from .leave_disclosure import canonical_absence_category
from .audit_log import (AMBIGUOUS_DECISION_REASON, FORMER_STAFF_MEMBER, erasure_departments, former_staff_label,
                        project_shared_decision, shared_decision_narratives,
                        shared_overtime_fact, withdrawal_wording)
from .access import keep_admin, keep_installation_admin, keep_role_cover
from .agent_grants import lock_agent_identity, revoke_grants
from .common import bump_inputs, expected, materialise_defaults
from .independence import today as local_today
from .organisation_settings import effective
from . import tags

ANONYMISED_FIELDS = ("given_name", "family_name", "title", "work_email", "work_phone", "work_extension", "staff_number", "pager", "directory_section", "short_code", "rota_name", "colour")
# The parts of an absence report's details that somebody typed; the organisation decides whether they go.
ABSENCE_REPORT_TEXTS = ("note", "document_reference")
AVAILABILITY_HISTORY_KINDS = ("availability", "availability.update", "availability.undo_update", "availability.restore")


def _current_rows(db, model, query, matches):
    """A deferred bulk flush must not leave personal data in new or reassigned records."""
    with db.no_autoflush:
        rows = list(db.scalars(query))
    rows = dict.fromkeys([*rows, *(row for row in [*db.new, *db.dirty] if isinstance(row, model))])
    return [row for row in rows if row in db and row not in db.deleted and matches(row)]


def _person_rows(db, model, person_id):
    query = select(model).where(model.person_id == person_id)
    return _current_rows(db, model, query,
                         lambda row: row.person_id == person_id)


_ERASURE_REQUEST = object()


def _request_scope(request, person, shared):
    return and_(request.department_id.in_(erasure_departments(person)),
                or_(request.person_id == person.id, request.id.in_(shared)))


def _request_scrub_fields(person, shared):
    """Load only scrub fields. Ordinary Session.get must never reuse a hidden request."""
    request = m.RequestRecord
    fields = request.__table__.c
    query = select(fields.id, fields.department_id, fields.person_id, fields.kind, fields.revision, fields.status,
                   fields.private_reason, fields.private_undo_note, fields.source_ref, fields.decision_reason,
                   fields.details, fields.overtime).where(_request_scope(fields, person, shared))
    return (select(request).options(undefer(request.private_undo_note)).from_statement(query)
            .execution_options(identity_token=_ERASURE_REQUEST))


def _erasure_requests(db, actor, person):
    """The leaver's own requests and proven copies, including links outside the actor's workspace graph."""
    from .availability import request_read_scope

    request = m.RequestRecord
    with db.no_autoflush:
        shared = shared_decision_narratives(db, erased_subject=person)
        # Keep ordinary in-session objects current only within the actor's request scope.
        visible = list(db.scalars(select(request).options(undefer(request.private_undo_note)).where(
            request.department_id == actor.department_id, request_read_scope(db, actor),
            _request_scope(request, person, shared))))
        # Pending ownership wins over stored ownership, including a move away from the leaver.
        pending = {row for row in [*db.new, *db.dirty, *db.deleted] if isinstance(row, request)}
        known = {row.id for row in [*visible, *pending]}
        hidden = [row for row in db.scalars(_request_scrub_fields(person, shared)) if row.id not in known]
        rows = [row for row in visible if row not in pending]
        if pending:
            allowed = set(db.scalars(erasure_departments(person).where(
                m.Department.id.in_({row.department_id for row in pending}))))
            rows.extend(row for row in pending if row not in db.deleted and row.department_id in allowed and (
                row.person_id == person.id or row.id in shared and not inspect(row).attrs.person_id.history.has_changes()))
    return [*rows, *hidden], shared


def _scrub_availability_history(db, person_id, availability_ids):
    rows = _current_rows(db, m.DefinitionHistory, select(m.DefinitionHistory).where(
        m.DefinitionHistory.object_id.in_(availability_ids), m.DefinitionHistory.kind.in_(AVAILABILITY_HISTORY_KINDS)),
        lambda row: row.object_id in availability_ids and row.kind in AVAILABILITY_HISTORY_KINDS)
    postgres = db.get_bind().dialect.name == "postgresql"
    count = 0
    for row in rows:
        if isinstance(row.snapshot, dict) and "private_reason" in row.snapshot and (not postgres or inspect(row).pending):
            row.snapshot = {key: value for key, value in row.snapshot.items() if key != "private_reason"}
            count += 1
    for kind, row, reason, snapshot in db.info.get("bulk", {}).get("history", []):
        if kind in AVAILABILITY_HISTORY_KINDS and getattr(row, "person_id", None) == person_id:
            count += int("private_reason" in snapshot)
            snapshot.pop("private_reason", None)
    if postgres:
        # Sanitize pending inserts first; the definer then sees current ownership without granting history UPDATE.
        db.flush()
        count += db.scalar(select(func.rota_redact_person_history(person_id)))
        for row in rows:
            db.expire(row, ["snapshot"])
    return count


def _scrub_absence_report(row, clear_texts):
    """The kind of absence stays, as the type of a leave does; a category that is not on the list is typed text and goes."""
    details = row.details or {}
    gone = {key for key in ABSENCE_REPORT_TEXTS if clear_texts and details.get(key)}
    if details.get("reporter_category") and canonical_absence_category(details["reporter_category"]) is None:
        gone.add("reporter_category")
    if gone:
        row.details = {key: value for key, value in details.items() if key not in gone}
    return bool(gone)


def _scrub_request_withdrawal(row):
    wording = withdrawal_wording(row.kind)
    if row.status != 'withdrawn' or not row.decision_reason or row.decision_reason == wording:
        return False
    approval = (row.details or {}).get('withdrawn_approval')
    if approval is not None and 'decision_reason' not in approval:
        # Older approved-leave withdrawals kept the prior approval reason in this column for Undo.
        row.details = {**row.details, 'withdrawn_approval': {**approval, 'decision_reason': row.decision_reason}}
    row.decision_reason = wording
    return True


def _scrub_request(row, person_id, proof, clear_texts):
    """Only the subject's own fields and proven copies of a shared decision may change."""
    own = row.person_id == person_id
    if not own and not proof:
        return False
    changed = own and _scrub_request_withdrawal(row)
    if own and row.kind == "absence_report":
        changed = _scrub_absence_report(row, clear_texts) or changed
    before = {key: getattr(row, key) for key in ('decision_reason', 'details', 'overtime')}
    projected = project_shared_decision(before, proof, status=row.status, revision=row.revision,
                                        source={'kind': row.kind})
    for key in before:
        if projected[key] != before[key]:
            setattr(row, key, projected[key])
            changed = True
    if own and (changed or row.private_reason or row.private_undo_note or row.source_ref):
        row.private_reason, row.private_undo_note, row.source_ref = "", None, None
        return True
    return changed


def _require_left_other_departments(db, actor, person_id, identity_ids):
    """The person record and its sign-ins are shared, so a current or later place in any other department keeps them."""
    today = local_today(db, actor.department_id)

    def held(model, *owned):
        return select(model.id).where(*owned, model.department_id != actor.department_id,
                                      or_(model.ends_on.is_(None), model.ends_on > today)).exists()

    places = [held(model, model.person_id == person_id, model.withdrawn.is_(False))
              for model in (m.Membership, m.ProgrammeMembership)]
    places.append(held(m.RoleBinding, m.RoleBinding.identity_id.in_(identity_ids), m.RoleBinding.revoked.is_(False)))
    require(not db.scalar(select(or_(*places))), "OPERATOR_REQUIRED",
            "This person still has a rank, a programme or a role in another department. Ask an admin there to end it first. "
            "Then remove this person's details", 403)


def scrub_imports(db, people):
    """How many imports changed, and how many of each kind were cleared for each person (a shared one counts for each)."""
    from . import imports, staff_import
    changed = {"staff_import_batches": staff_import.scrub_for_people(db, people),
               "import_batches": imports.scrub_for_people(db, people)}
    return (sum(map(len, changed.values())),
            {person: {table: sum(person in cleared for cleared in batches) for table, batches in changed.items()}
             for person in people})


def anonymise(db, actor, command, settings):
    require_role(actor, "admin")
    s.Decision.model_validate(command.payload)  # the reason goes to the audit log
    person = person_access(db, actor, command.target_id)
    expected(person, command.expected_revision)
    require(not person.active, "PERSON_ACTIVE", "Mark the person as left (inactive) first, then remove their details", 409)
    identities = sorted(_person_rows(db, m.Identity, person.id), key=lambda identity: identity.id)
    identity_ids = {identity.id for identity in identities}
    if identities:
        keep_role_cover(db, identity_ids)
        keep_installation_admin(db, actor, identity_ids=identity_ids)
        keep_admin(db, actor.department_id, identity_ids)
    _require_left_other_departments(db, actor, person.id, identity_ids)
    # Account and identity locks precede person and session writes, as in credential edits and consent.
    for identity in identities:
        lock_link_account(db, identity.id)
    for identity in identities:
        lock_agent_identity(db, identity.id)
    affected = 1
    name = former_staff_label(person.id)
    db.info.pop("former_staff", None)  # services/former_staff.py read it before this removal
    person.display_name, person.tags, person.rota_aliases = name, [], []
    for row in tags.members(db, kind="people", member_id=person.id):
        tags.remove_member(db, actor, row, "Former staff member: details removed")
        affected += 1
    for field in ANONYMISED_FIELDS:
        setattr(person, field, "")
    person.revision += 1
    erased = db.info.setdefault("anonymised_records", {}) if db.info.get("bulk") else {}
    # Erasure spans departments. Give the receipt writer only field names to clear, never records to disclose.
    erased[person.id] = (*ANONYMISED_FIELDS, "display_name", "tags", "rota_aliases", "contacts")
    scrubbed = {}
    availability_ids = set()
    requests, shared = _erasure_requests(db, actor, person)
    clear_texts = effective(db, actor.organisation_id).clear_leaver_absence_notes
    scrubbed["requests"] = 0
    for row in requests:
        changed = _scrub_request(row, person.id, shared.get(row.id), clear_texts)
        scrubbed["requests"] += int(changed)
        if row.person_id == person.id or changed:
            fields = ("private_undo_note", "details", "overtime")
            if row.status == "withdrawn" or row.id in shared:
                fields += ("decision_reason",)
            erased[row.id] = fields
    affected += scrubbed["requests"]
    for model, fields in ((m.Availability, {"private_reason": "", "source_ref": None}),
                          (m.AvailabilityPattern, {"note": ""}), (m.StaffWish, {"note": ""})):
        rows = _person_rows(db, model, person.id)
        if model is m.Availability:
            availability_ids = {row.id for row in rows}
        cleared = 0
        for row in rows:
            if any(getattr(row, field) for field in fields):
                cleared += 1
                for field, empty in fields.items():
                    setattr(row, field, empty)
            erased[row.id] = tuple(fields)
        scrubbed[model.__tablename__] = cleared
        affected += cleared
    contacts = _person_rows(db, m.PersonContact, person.id)
    for row in contacts:
        materialise_defaults(row)
    held = [row for row in contacts if row.value or row.visibility_override is not None]
    for row in held:
        row.value, row.visibility_override, row.revision = "", None, row.revision + 1
    erased.update((row.id, ("value", "visibility_override")) for row in contacts)
    scrubbed["person_contacts"] = len(held)
    affected += len(held)
    fact = m.SchedulingFact
    offers = list(db.scalars(select(fact).where(shared_overtime_fact(db, fact, erased_subject=person))))
    for offer in offers:
        offer.reason = AMBIGUOUS_DECISION_REASON
    scrubbed["scheduling_facts"] = len(offers)
    affected += len(offers)
    scrubbed["availability_history"] = _scrub_availability_history(db, person.id, availability_ids)
    from .bulk_staged import scrub_for_person
    scrubbed["bulk_staged"] = scrub_for_person(db, person.id)
    from . import leave_balances
    scrubbed["leave_allowances"] = leave_balances.scrub_for_person(db, actor.organisation_id, person.id)
    affected += scrubbed["bulk_staged"] + scrubbed["leave_allowances"]
    if db.info.get("bulk"):
        # The batch boundary empties the import rows of all its people in one pass (bulk._batch), then adds each
        # person's imports to these counts (bulk._add_import_counts).
        db.info["bulk"].setdefault("import_people", set()).add(person.id)
    else:
        changed, counts = scrub_imports(db, {person.id})
        scrubbed.update(counts[person.id])
        affected += changed
    feeds = [row for row in _person_rows(db, m.CalendarFeed, person.id) if not row.revoked]
    for row in feeds:
        row.revoked = True
    scrubbed["calendar_feeds"] = len(feeds)
    affected += len(feeds)
    deliveries = _current_rows(db, m.EmailDelivery, select(m.EmailDelivery).where(
        (m.EmailDelivery.person_id == person.id) | m.EmailDelivery.identity_id.in_(identity_ids)),
        lambda row: bool(row.address) and (row.person_id == person.id or row.identity_id in identity_ids))
    for row in deliveries:
        materialise_defaults(row)
        row.address, row.revision = "", row.revision + 1
    scrubbed["email_deliveries"] = len(deliveries)
    affected += len(deliveries)
    users = store_for(settings)
    # Stage all sign-in removals before touching the file so rollback can preserve the final recovery admin.
    for identity in identities:
        identity.disabled = True
    from .auth_configuration import protect_break_glass, remove_identity_bindings
    protect_break_glass(db, settings)
    remove_identity_bindings(db, actor, identity_ids, command.payload["reason"])
    G = m.AgentGrant
    # End grants and sessions before rewriting identity.subject, whose unique-key update takes FOR UPDATE on identities.
    scrubbed["agent_grants"] = revoke_grants(db, G.organisation_id == actor.organisation_id,
        (G.person_id == person.id) | G.identity_id.in_(identity_ids), acted_by=actor.identity_id,
        reason="Former staff member: details removed")
    affected += scrubbed["agent_grants"]
    usernames = []
    for identity in identities:
        moment = m.now()
        sessions = _current_rows(db, m.Session, select(m.Session).where(m.Session.identity_id == identity.id),
            lambda row: row.identity_id == identity.id and
                session_active(session_activity_state(db, row), moment))
        people = session_people(db, sessions)
        for session in sessions:
            materialise_defaults(session)
            revoke_session(session)
            session_event(db, session, people.get(session.id), "auth.session_revoke", actor_id=actor.identity_id)
        accounts = _current_rows(db, m.Account, select(m.Account).where(m.Account.identity_id == identity.id),
                                 lambda row: row.identity_id == identity.id)
        affected += 1 + len(sessions) + len(accounts)
        for account in accounts:
            materialise_defaults(account)
            usernames.append(account.username)
            account.username, account.email, account.revision = f"former-{identity.id[:8]}", "", account.revision + 1
    for identity in identities:
        materialise_defaults(identity)
        identity.display_name, identity.disabled, identity.revision = name, True, identity.revision + 1
        identity.subject = f"former:{identity.id}"
        erased[identity.id] = ("display_name", "subject")
    if users is not None:
        for username in usernames:
            written(lambda: users.remove(username))
    bump_inputs(db, actor)
    from .read_projections import forget_names
    forget_names(db, actor.organisation_id)
    return {"record": record(person), "scrubbed": scrubbed, "affected_count": affected}
