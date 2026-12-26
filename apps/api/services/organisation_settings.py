"""An organisation's own settings: one store, one reader, one save.

Its name, timezone, week start and shared search are columns of the organisation, because rotas are planned with them.
Every other organisation-wide setting is a field of schemas.OrganisationSettings, stored only where it differs from its
default, so a changed default reaches each organisation that never chose. Both are saved together, on the organisation's
revision, with one history. Never read the stored values directly: `effective` fills in the defaults.
"""
from dataclasses import replace

from sqlalchemy import and_, func, or_, select, update

from apps.api import models as m
from apps.api.auth import department_person
from apps.api.errors import require
from apps.api.serialization import record
from packages.contracts import schemas as s
from .access import SWAP_AUTOMATION_ISSUER, can_edit_organisation_settings, organisation_identities
from .common import expected, history

# Payload name -> the organisation's column.
DETAILS = {'organisation_name': 'name', 'timezone': 'timezone', 'week_start': 'week_start',
           'share_people_between_departments': 'share_people_between_departments'}


def require_editor(db, actor):
    require(can_edit_organisation_settings(db, actor), 'ORGANISATION_ADMIN_REQUIRED',
            f"Changing organisation-wide settings requires the {s.ROLE_LABELS[s.INSTALLATION_ADMIN_ROLE]} role", 403)


def _row(db, organisation_id):
    return db.scalar(select(m.OrganisationSettings).where(m.OrganisationSettings.organisation_id == organisation_id))


def effective(db, organisation_id) -> s.OrganisationSettings:
    """The organisation's settings with each default filled in."""
    row = _row(db, organisation_id)
    # A newer release may have stored a setting this one does not know yet.
    known = s.OrganisationSettings.model_fields
    return s.OrganisationSettings.model_validate({key: value for key, value in (row.values if row else {}).items() if key in known})


def invitable(domains, email):
    return not domains or email.rpartition('@')[2].lower() in domains


def require_invitable(db, organisation_id, email):
    domains = effective(db, organisation_id).invitation_email_domains
    require(invitable(domains, email), 'INVITATION_DOMAIN',
            f"Your organisation only invites addresses at {', '.join(domains)}", 409)


def keep(db, actor, organisation, reason, *, before=None):
    """One history of the organisation, whichever command saved it: the row and its stored settings together."""
    row = _row(db, organisation.id)
    now = dict(row.values) if row else {}
    history(db, actor, 'organisation_settings', organisation, reason,
            snapshot_extra={'settings': now, 'settings_before': now if before is None else before})


def change(db, actor, command, settings):
    require_editor(db, actor)
    require(command.target_id == actor.organisation_id, 'NOT_FOUND', 'Organisation not found', 404)
    value = s.OrganisationSettingsInput.model_validate(command.payload)
    if value.settings.get('email_settings') is not None:
        from .email_settings import sender_allowed
        email = s.EmailSettings.model_validate(value.settings['email_settings'])
        require(not email.smtp_enabled or sender_allowed(email, settings), 'EMAIL_SENDER_NOT_ALLOWED',
                'This installation cannot send from that address. Use an address the operator has approved.', 422)
    organisation = db.get(m.Organisation, actor.organisation_id)
    expected(organisation, command.expected_revision)
    details = {name: given for name in DETAILS if (given := getattr(value, name)) is not None}
    previous = {name: getattr(organisation, DETAILS[name]) for name in details}
    row = _row(db, organisation.id)
    stored = dict(row.values) if row else {}
    if value.settings:
        previous['settings'] = {key: stored.get(key) for key in value.settings}
    defaults = s.OrganisationSettings().model_dump(mode='json')
    merged_settings = {**stored, **value.settings}
    for key, given in value.settings.items():
        if given is None:
            merged_settings.pop(key, None)
    chosen = {key: kept for key, kept in merged_settings.items()
              if kept is not None and kept != defaults.get(key)}
    changed = {name for name, given in details.items() if given != previous[name]}
    if changed or chosen != stored:
        for name in changed:
            setattr(organisation, DETAILS[name], details[name])
        if chosen != stored:
            if row is None:
                db.add(m.OrganisationSettings(organisation_id=organisation.id, values=chosen))
            else:
                row.values, row.revision = chosen, row.revision + 1
        organisation.revision += 1
        from .audit_log import note_changes
        note_changes(db, {**{DETAILS[name]: (previous[name], details[name]) for name in changed},
                          **{key: (stored.get(key, defaults.get(key)), chosen.get(key, defaults.get(key)))
                             for key in {*stored, *chosen}}})
        if 'timezone' in changed:
            # Events are materialised in the organisation's timezone: every department checks its own again.
            db.execute(update(m.Department).where(m.Department.organisation_id == organisation.id)
                       .values(events_checked_on=None))
        db.flush()
        keep(db, actor, organisation, value.reason, before=stored)
    return {'organisation': record(organisation), 'previous': previous}


def acting_in(db, actor, department_id):
    """The actor as an administrator of another department of their organisation, for a role change there. Developer
    access stays with each department's own Developers."""
    if department_id in (None, actor.department_id):
        return actor
    require(not db.info.get('bulk') and can_edit_organisation_settings(db, actor) and db.scalar(select(m.Department.id).where(
        m.Department.id == department_id, m.Department.organisation_id == actor.organisation_id)) is not None,
        'NOT_FOUND', 'Record not found', 404)
    return replace(actor, department_id=department_id, roles=frozenset({'admin', s.INSTALLATION_ADMIN_ROLE}))


def member_identities(actor):
    """Sign-ins that belong to this organisation: a role in one of its departments, now or before, or one of its people."""
    departments = select(m.Department.id).where(m.Department.organisation_id == actor.organisation_id)
    return and_(organisation_identities(actor), or_(m.Identity.person_id.is_not(None),
        m.Identity.id.in_(select(m.RoleBinding.identity_id).where(m.RoleBinding.department_id.in_(departments)))))


def members(db, actor):
    """Everyone who can sign in to the organisation, with the roles they hold or will hold in each department."""
    require_editor(db, actor)
    from scripts.system_command import MAINTENANCE_ISSUER
    from .independence import today
    departments = list(db.scalars(select(m.Department.id).where(m.Department.organisation_id == actor.organisation_id)))
    days = {department_id: today(db, department_id) for department_id in departments}
    held = {}
    for row in db.scalars(select(m.RoleBinding).where(m.RoleBinding.department_id.in_(departments), m.RoleBinding.revoked.is_(False))
                          .order_by(m.RoleBinding.department_id, m.RoleBinding.role, m.RoleBinding.starts_on)):
        if row.ends_on is None or row.ends_on > days[row.department_id]:
            held.setdefault(row.identity_id, []).append({name: getattr(row, name) for name in s.OrganisationMemberRole.model_fields})
    rows = db.execute(select(m.Identity.id, m.Identity.display_name, m.Identity.disabled).where(
        member_identities(actor), m.Identity.issuer.not_in([SWAP_AUTOMATION_ISSUER, MAINTENANCE_ISSUER]))
        .order_by(func.lower(m.Identity.display_name), m.Identity.id))
    return {'members': [{'id': row.id, 'name': row.display_name, 'disabled': row.disabled, 'roles': held.get(row.id, [])}
                        for row in rows]}


def overview(db, actor):
    """What the Organisation page shows beside the organisation itself: its settings, and each department with who
    administers it now."""
    require_editor(db, actor)
    from .access import live_role_holder
    from .independence import today
    departments = list(db.scalars(select(m.Department).where(m.Department.organisation_id == actor.organisation_id)
                                  .order_by(func.lower(m.Department.name), m.Department.id)))
    ids = [department.id for department in departments]
    admins = {}
    for binding, name in db.execute(select(m.RoleBinding, m.Identity.display_name)
                                    .join(m.Identity, m.Identity.id == m.RoleBinding.identity_id)
                                    .where(m.RoleBinding.department_id.in_(ids), m.RoleBinding.role == 'admin',
                                           m.RoleBinding.revoked.is_(False)).order_by(m.Identity.display_name)):
        if live_role_holder(db, binding, today(db, binding.department_id)):
            admins.setdefault(binding.department_id, {})[binding.identity_id] = name
    people = {identifier: count for identifier, count in db.execute(select(m.Department.id, select(func.count()).select_from(m.Person).where(
        m.Person.active.is_(True), department_person(actor.organisation_id, m.Department.id)).scalar_subquery())
        .where(m.Department.id.in_(ids)))}
    return {'settings': effective(db, actor.organisation_id).model_dump(mode='json'),
            'departments': [{'id': department.id, 'name': department.name, 'people': people[department.id],
                             'admins': list(admins.get(department.id, {}).values())} for department in departments]}
