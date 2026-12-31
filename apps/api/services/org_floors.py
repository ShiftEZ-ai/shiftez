"""Organisation-wide compliance floors and their independent lifecycle."""
from datetime import date

from sqlalchemy import select

from apps.api import models as m
from apps.api.auth import _local_today, require_catalogue_read, require_role
from apps.api.errors import require
from apps.api.serialization import record
from packages.contracts import schemas as s
from .audit_log import record_event
from .reviews import person_key


def _floor_definition(value: s.OrganisationComplianceFloorInput) -> dict:
    raw = dict(value.definition)
    rule = dict(raw.get('rule') or raw)
    scope = dict(raw.get('scope') or {})
    # The floor contract uses a compact everyone marker while domain policies use an empty scope.
    scope.pop('everyone', None)
    definition = {'schema_version': 1, 'scope': scope, 'severity': 'mandatory', 'strength': 'medium',
                  'balance_between_people': True, 'exception_allowed': False, 'rule': {**rule, 'kind': value.kind},
                  'overrides': [], 'per_person': [], 'listed_only': False}
    # Reuse the canonical primitive validators so a floor cannot enter the shared snapshot in a shape a solver cannot
    # understand. The public contract above narrows the scope before this broader policy schema runs.
    return s.PolicyDefinition.model_validate(definition).model_dump(mode='json')


def projected(row, *, as_of: date | None = None):
    """Project one active floor into the immutable policy shape consumed by domain code."""
    data = row if isinstance(row, dict) else record(row)
    if data.get('status') != 'active':
        return None
    if as_of is not None:
        starts_on = date.fromisoformat(data['starts_on']) if isinstance(data['starts_on'], str) else data['starts_on']
        ends_on = date.fromisoformat(data['ends_on']) if isinstance(data['ends_on'], str) else data['ends_on']
        if starts_on > as_of or (ends_on is not None and ends_on <= as_of):
            return None
    return {**data, 'department_id': None, 'organisation_id': data['organisation_id'], 'active': True,
            'org_floor': True, 'scope_level': 'organisation', 'mandatory': True, 'never_overridden': True,
            'definition': {**data['definition'], 'severity': 'mandatory', 'exception_allowed': False, 'overrides': [], 'org_floor': True}}


def projected_rows(rows, *, as_of: date | None = None):
    return [item for row in rows if (item := projected(row, as_of=as_of)) is not None]


def active_rows(db, organisation_id, *, as_of: date | None = None):
    return projected_rows(db.scalars(select(m.OrganisationComplianceFloor).where(
        m.OrganisationComplianceFloor.organisation_id == organisation_id,
        m.OrganisationComplianceFloor.status == 'active').order_by(
            m.OrganisationComplianceFloor.starts_on, m.OrganisationComplianceFloor.id)), as_of=as_of)


def list_floors(db, actor):
    # Organisation settings editors need the complete lifecycle for their management screen. Department rules readers
    # get only floors that bind today, so proposed, retired, future and ended records never leak into the department UI.
    from .access import can_edit_organisation_settings
    can_manage = can_edit_organisation_settings(db, actor)
    if can_manage:
        floors = [record(row) for row in db.scalars(select(m.OrganisationComplianceFloor).where(
            m.OrganisationComplianceFloor.organisation_id == actor.organisation_id).order_by(
                m.OrganisationComplianceFloor.created_at, m.OrganisationComplianceFloor.id))]
    else:
        require_catalogue_read(actor, 'policies')
        as_of = _local_today(db, actor.department_id)
        if as_of is None:
            organisation = db.get(m.Organisation, actor.organisation_id)
            as_of = m.now().date()
            if organisation is not None and organisation.timezone:
                try:
                    from zoneinfo import ZoneInfo
                    as_of = m.now().astimezone(ZoneInfo(organisation.timezone)).date()
                except (KeyError, ValueError):
                    pass
        floors = active_rows(db, actor.organisation_id, as_of=as_of)
    return {'floors': floors, 'can_manage': can_manage}


def propose(db, actor, value):
    require_role(actor, s.INSTALLATION_ADMIN_ROLE)
    value = s.OrganisationComplianceFloorInput.model_validate(value)
    row = m.OrganisationComplianceFloor(organisation_id=actor.organisation_id, name=value.name, kind=value.kind,
        definition=_floor_definition(value), starts_on=value.starts_on, ends_on=value.ends_on,
        proposed_by=actor.identity_id)
    db.add(row)
    db.flush()
    record_event(db, actor, 'organisation.compliance_floor.propose', reason=value.reason or 'Compliance floor proposed',
                 target_id=row.id, changes={'status': (None, row.status), 'definition': (None, row.definition)})
    return record(row)


def _load(db, actor, floor_id):
    row = db.scalar(select(m.OrganisationComplianceFloor).where(
        m.OrganisationComplianceFloor.id == floor_id,
        m.OrganisationComplianceFloor.organisation_id == actor.organisation_id))
    require(row is not None, 'NOT_FOUND', 'Compliance floor not found', 404)
    return row


def _independent(db, actor, row):
    require(person_key(db, row.proposed_by) != person_key(db, actor.identity_id), 'INDEPENDENT_APPROVAL',
            'Another authorised person must approve this compliance floor', 409)


def activate(db, actor, floor_id, reason='Compliance floor activated'):
    require_role(actor, s.INSTALLATION_ADMIN_ROLE)
    row = _load(db, actor, floor_id)
    require(row.status == 'proposed', 'WORKFLOW_STATE', 'Only a proposed compliance floor can be activated', 409)
    _independent(db, actor, row)
    row.status, row.approved_by, row.revision = 'active', actor.identity_id, row.revision + 1
    row.updated_at = m.now()
    record_event(db, actor, 'organisation.compliance_floor.activate', reason=reason, target_id=row.id,
                 changes={'status': ('proposed', 'active'), 'approved_by': (None, actor.identity_id)})
    return record(row)


def retire(db, actor, floor_id, reason='Compliance floor retired'):
    require_role(actor, s.INSTALLATION_ADMIN_ROLE)
    row = _load(db, actor, floor_id)
    require(row.status == 'active', 'WORKFLOW_STATE', 'Only an active compliance floor can be retired', 409)
    _independent(db, actor, row)
    row.status, row.retired_at, row.revision = 'retired', m.now(), row.revision + 1
    row.updated_at = m.now()
    record_event(db, actor, 'organisation.compliance_floor.retire', reason=reason, target_id=row.id,
                 changes={'status': ('active', 'retired')})
    return record(row)


def restore(db, actor, floor_id, reason='Compliance floor restored'):
    require_role(actor, s.INSTALLATION_ADMIN_ROLE)
    row = _load(db, actor, floor_id)
    require(row.status == 'retired', 'WORKFLOW_STATE', 'Only a retired compliance floor can be restored', 409)
    _independent(db, actor, row)
    row.status, row.retired_at, row.revision = 'active', None, row.revision + 1
    row.updated_at = m.now()
    record_event(db, actor, 'organisation.compliance_floor.restore', reason=reason, target_id=row.id,
                 changes={'status': ('retired', 'active')})
    return record(row)
