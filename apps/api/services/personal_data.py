"""Audited self download and verification of mutable leaver records in the database."""
from sqlalchemy import String, cast, or_, select

from apps.api import models as m
from apps.api.auth import live_session_clause, person_access, require_role
from apps.api.errors import require
from apps.api.serialization import json_value
from . import audit_log, auth_configuration, bulk_staged, contacts, imports, leave_balances, leavers, self_profile, staff_import
from .organisation_settings import effective


def _require_session(actor, role):
    require_role(actor, role)
    require(actor.session_id and not actor.agent_grant_id and not actor.support_grant_id,
            "FORBIDDEN", "A personal sign-in is required", 403)


def export_self(db, actor, correlation_id):
    _require_session(actor, "staff")
    require(actor.person_id, "PERSON_REQUIRED", "Your account is not linked to a person", 403)
    person = person_access(db, actor, actor.person_id)
    # A global identity may hold roles elsewhere. Never select by sign-in alone or include
    # the profile's related people, internal references, decision text or arbitrary JSON.
    read = self_profile.department_reader(db, actor)
    records = self_profile.dated_records(read, person.id)
    for model, fields in (
        (m.Availability, {"start", "end", "kind", "status", "retracted"}),
        (m.RequestRecord, {"start", "end", "kind", "status"}),
        (m.AvailabilityPattern, {"starts_on", "ends_on", "start_time", "end_time", "status", "weekdays"}),
        (m.StaffWish, {"first_day", "last_day", "kind", "points", "status", "outcome"}),
    ):
        records[model.__tablename__] = read(model, {"id", "person_id"} | fields, model.person_id == person.id)
    fields = ("id", "display_name", "given_name", "family_name", "title", "staff_number",
              "short_code", "rota_name", "directory_section", "active", "inactive_from")
    # Unscoped legacy contact fields are safe only through the department's disclosure policy.
    source = {"id": person.id, **{field: getattr(person, field) for field in contacts.LEGACY_FIELDS}}
    visible = contacts.visible_contacts(db, actor, [source])[person.id]
    audit_log.record_event(db, actor, "person.dsar.export", target_id=person.id,
                           reason="Personal data downloaded", correlation_id=correlation_id)
    return {"format": 1, "organisation_id": actor.organisation_id, "department_id": actor.department_id,
            "person_id": person.id, "person": {key: json_value(getattr(person, key)) for key in fields},
            "contacts": [{"name": row["name"], "value": row["value"]} for row in visible], "records": records}


def _sign_in_remains(db, name, sign_ins, identity_ids):
    account = m.Account
    for row in sign_ins:
        subject = leavers.former_subject(row.id)
        if (not row.disabled or row.display_name != name or row.subject != subject
                or row.subject_normalized != subject.casefold()):
            return True
    for row in db.scalars(select(account).where(account.identity_id.in_(identity_ids))):
        username = leavers.former_username(row.identity_id)
        if row.email or row.email_normalized or row.username != username or row.username_normalized != username.casefold():
            return True
    if db.scalar(select(m.Session.id).where(
            m.Session.identity_id.in_(identity_ids), live_session_clause(db=db)).limit(1)):
        return True
    if identity_ids:
        config = db.get(m.AuthConfiguration, auth_configuration.SINGLETON)
        if config:
            for data in (config.data, (config.previous or {}).get("data", {})):
                if any(item["identity_id"] in identity_ids for item in data.get("institutional_bindings", [])):
                    return True
    return False


def _request_remains(db, organisation_id, person_id, departments):
    request = m.RequestRecord
    clear = effective(db, organisation_id).clear_leaver_absence_notes
    shared = audit_log.shared_decision_narratives(db, erased_subject=person_id)
    query = select(request).where(request.department_id.in_(departments),
                                  or_(request.person_id == person_id, request.id.in_(shared)))
    for row in db.scalars(query.execution_options(yield_per=100)):
        if row.person_id == person_id:
            if leavers.withdrawal_needs_scrub(row):
                return True
            if row.kind == "absence_report" and leavers.absence_fields_to_remove(row.details or {}, clear):
                return True
        fields = {key: getattr(row, key) for key in ("decision_reason", "details", "overtime")}
        if fields != audit_log.project_shared_decision(fields, shared.get(row.id), status=row.status,
                                                       revision=row.revision, source={"kind": row.kind}):
            return True
    fact = m.SchedulingFact
    return bool(db.scalar(select(fact.id).where(fact.department_id.in_(departments),
        fact.reason != audit_log.AMBIGUOUS_DECISION_REASON,
        audit_log.shared_overtime_fact(db, fact, erased_subject=person_id)).limit(1)))


def _verified(db, organisation_id, person):
    pid = person.id
    name = audit_log.former_staff_label(pid)
    if (person.active or person.display_name != name or person.tags or person.rota_aliases
            or any(getattr(person, field) for field in leavers.ANONYMISED_FIELDS)
            or not db.scalar(audit_log.erased_people(organisation_id, [pid]))):
        return False

    # Leavers are scrubbed across the organisation. Only the boolean leaves this function.
    departments = select(m.Department.id).where(m.Department.organisation_id == organisation_id)
    identity = m.Identity
    sign_ins = db.execute(select(identity.id, identity.disabled, identity.display_name,
                                 identity.subject, identity.subject_normalized).where(identity.person_id == pid)).all()
    identities = {row.id for row in sign_ins}
    if _sign_in_remains(db, name, sign_ins, identities):
        return False

    def found(model, *criteria):
        return db.scalar(select(model.id).where(model.department_id.in_(departments), *criteria).limit(1)) is not None

    contact, grant, delivery = m.PersonContact, m.AgentGrant, m.EmailDelivery
    # SQL NULL and the JSON literal null both mean no override to the contact reader.
    values = select(contact.value, contact.visibility_override).where(
        contact.person_id == pid, contact.department_id.in_(departments))
    if any(value or override is not None for value, override in db.execute(values)):
        return False
    if (found(m.TagMember, m.TagMember.kind == "people", m.TagMember.member_id == pid)
            or found(m.CalendarFeed, m.CalendarFeed.person_id == pid, m.CalendarFeed.revoked.is_(False))
            or found(grant, grant.revoked_at.is_(None), or_(grant.person_id == pid, grant.identity_id.in_(identities)))
            or found(delivery, delivery.address != "", or_(delivery.person_id == pid, delivery.identity_id.in_(identities)))):
        return False
    for model, fields in leavers.PRIVATE_FIELDS:
        if found(model, model.person_id == pid, or_(*(getattr(model, key) != "" for key in fields))):
            return False
    if _request_remains(db, organisation_id, pid, departments):
        return False

    history = m.DefinitionHistory
    owned = select(m.Availability.id).where(m.Availability.person_id == pid, m.Availability.department_id.in_(departments))
    snapshots = select(history.snapshot).where(history.kind.in_(leavers.AVAILABILITY_HISTORY_KINDS),
        history.department_id.in_(departments), history.object_id.in_(owned))
    if any("private_reason" in row for row in db.scalars(snapshots.execution_options(yield_per=100))):
        return False
    if any(leave_balances.personal_allowances(db, organisation_id, pid)):
        return False
    for module in (imports, staff_import):
        if any(module.personal_rows(db, {pid}, departments=departments)):
            return False
    stage = m.BulkStaged
    staged = select(stage).where(stage.department_id.in_(departments), cast(stage.payload, String) != "{}")
    return not any(bulk_staged.personal_rows(db, rows, {pid})
                   for rows in db.scalars(staged.execution_options(yield_per=100)).partitions())


def verify_erasure(db, actor, person_id, correlation_id):
    _require_session(actor, "admin")
    person = person_access(db, actor, person_id)
    verified = _verified(db, actor.organisation_id, person)
    audit_log.record_event(db, actor, "person.dsar.verify", target_id=person.id,
                           reason="Leaver erasure checked", correlation_id=correlation_id,
                           detail={"verified": verified})
    return {"person_id": person.id, "scope": "leaver_database_records", "verified": verified}
