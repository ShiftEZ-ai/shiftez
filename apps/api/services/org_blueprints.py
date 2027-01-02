"""Organisation-owned copy-on-adopt policy blueprints with immutable provenance and drift detection."""
from copy import deepcopy
from datetime import date
import hashlib
import json
from types import SimpleNamespace

from sqlalchemy import select, update

from apps.api import models as m
from apps.api.auth import require_catalogue_read, require_role
from apps.api.errors import require
from apps.api.serialization import record
from packages.contracts import schemas as s
from packages.domain.rule_serialization import stored_definition
from .access import can_edit_organisation_settings
from .audit_log import record_event
from .common import expected
from .organisation_settings import require_editor
from . import independence

_LIFECYCLE_ONLY_FIELDS = frozenset({'replaces_id', 'merged_ids', 'seeded_line_ids'})


def canonical_definition_for_hash(definition: dict) -> dict:
    """Normalize a rule definition without lifecycle-only links so blueprint and policy hashes match."""
    clean = stored_definition(definition)
    normalized = s.PolicyDefinition.model_validate(clean, context={'historical': True}).model_dump(mode='json')
    for key in _LIFECYCLE_ONLY_FIELDS:
        normalized.pop(key, None)
    return normalized


def content_hash(rule_kind: str, definition_json: dict) -> str:
    """Deterministic SHA-256 over canonical JSON of rule_kind and definition_json."""
    payload = {'rule_kind': rule_kind, 'definition': canonical_definition_for_hash(definition_json)}
    encoded = json.dumps(payload, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()


def compute_blueprint_drift(policy_row: dict, blueprint_row) -> dict | None:
    """Compute compact drift state for a department policy carrying immutable blueprint provenance."""
    blueprint_id = policy_row.get('blueprint_id')
    if not blueprint_id:
        return None
    adopted_rev = policy_row.get('blueprint_revision')
    adopted_hash = policy_row.get('blueprint_content_hash')
    current_hash = content_hash(policy_row['kind'], policy_row['definition'])
    locally_modified = bool(adopted_hash) and current_hash != adopted_hash
    if blueprint_row is None or blueprint_row.status == 'archived':
        status = 'blueprint_archived'
        latest_rev = (blueprint_row.published_revision or blueprint_row.revision) if blueprint_row is not None else None
        latest_hash = (blueprint_row.published_content_hash or blueprint_row.content_hash) if blueprint_row is not None else None
        bp_status = 'archived'
        bp_name = blueprint_row.name if blueprint_row is not None else None
    else:
        latest_rev = blueprint_row.published_revision
        latest_hash = blueprint_row.published_content_hash
        bp_status = blueprint_row.status
        bp_name = blueprint_row.name
        update_available = (
            latest_rev is not None
            and latest_hash is not None
            and (adopted_rev != latest_rev or adopted_hash != latest_hash)
        )
        if update_available and locally_modified:
            status = 'update_available_and_locally_modified'
        elif update_available:
            status = 'update_available'
        elif locally_modified:
            status = 'locally_modified'
        else:
            status = 'in_sync'
    return {
        'status': status,
        'blueprint_id': blueprint_id,
        'blueprint_name': bp_name,
        'blueprint_status': bp_status,
        'adopted_revision': adopted_rev,
        'latest_revision': latest_rev,
        'adopted_content_hash': adopted_hash,
        'current_content_hash': current_hash,
        'latest_content_hash': latest_hash,
    }


def _load(db, actor, blueprint_id: str, *, preview=False) -> m.OrganisationPolicyBlueprint:
    query = select(m.OrganisationPolicyBlueprint).where(
        m.OrganisationPolicyBlueprint.id == blueprint_id,
        m.OrganisationPolicyBlueprint.organisation_id == actor.organisation_id,
    )
    # Serialize adoption with changes so the adopter cannot commit between selecting
    # the departments to invalidate and committing the new blueprint state.
    row = db.scalar(query if preview else query.with_for_update())
    require(row is not None, 'NOT_FOUND', 'Policy blueprint not found', 404)
    return row


def _refresh_adopters(db, blueprint):
    # The shared catalogue revision also participates in saved rota checks. Only the
    # policy list's drift metadata changes here, never the adopted scheduling rules.
    adoption = m.PolicyBlueprintAdoption
    adopters = select(adoption.department_id).join(
        m.Policy, (m.Policy.id == adoption.policy_id) & (m.Policy.department_id == adoption.department_id),
    ).where(adoption.organisation_id == blueprint.organisation_id, adoption.blueprint_id == blueprint.id,
            m.Policy.status != 'retired')
    db.execute(update(m.Department).where(
        m.Department.organisation_id == blueprint.organisation_id, m.Department.id.in_(adopters),
    ).values(blueprint_drift_revision=m.Department.blueprint_drift_revision + 1))


def _policy_with_provenance(policy: m.Policy, adoption: m.PolicyBlueprintAdoption) -> dict:
    return {
        **record(policy),
        'blueprint_id': adoption.blueprint_id,
        'blueprint_revision': adoption.blueprint_revision,
        'blueprint_content_hash': adoption.blueprint_content_hash,
    }


def _department_policies_for(db, department_id: str, blueprint_ids) -> dict[str, list[tuple[m.Policy, m.PolicyBlueprintAdoption]]]:
    ids = list(blueprint_ids)
    if not ids:
        return {}
    rows = list(db.execute(
        select(m.Policy, m.PolicyBlueprintAdoption)
        .join(
            m.PolicyBlueprintAdoption,
            (m.PolicyBlueprintAdoption.policy_id == m.Policy.id)
            & (m.PolicyBlueprintAdoption.department_id == m.Policy.department_id),
        )
        .where(
            m.Policy.department_id == department_id,
            m.Policy.status != 'retired',
            m.PolicyBlueprintAdoption.blueprint_id.in_(ids),
        )
        .order_by(m.Policy.created_at.desc(), m.Policy.id.desc())
    ))
    grouped: dict[str, list[tuple[m.Policy, m.PolicyBlueprintAdoption]]] = {}
    for policy, adoption in rows:
        grouped.setdefault(adoption.blueprint_id, []).append((policy, adoption))
    return grouped


def _adoption_summary(blueprint: m.OrganisationPolicyBlueprint,
                      policies: list[tuple[m.Policy, m.PolicyBlueprintAdoption]]) -> dict | None:
    if not policies:
        return None
    primary, adoption = next(((p, a) for p, a in policies if p.status == 'active'), policies[0])
    pending = next((p for p, _ in policies if p.status == 'proposed'), None)
    drift = compute_blueprint_drift(_policy_with_provenance(primary, adoption), blueprint)
    return {
        'policy_id': primary.id,
        'policy_name': primary.name,
        'policy_status': primary.status,
        'adopted_revision': adoption.blueprint_revision,
        'adopted_content_hash': adoption.blueprint_content_hash,
        'drift_status': drift['status'] if drift else None,
        'pending_proposal_id': pending.id if pending is not None else None,
    }


def list_blueprints(db, actor, *, status: str | None = None) -> dict:
    require_catalogue_read(actor, 'policies')
    can_manage = can_edit_organisation_settings(db, actor)
    if not can_manage and status is not None and status != 'published':
        return {'blueprints': [], 'can_manage': False}
    query = select(m.OrganisationPolicyBlueprint).where(
        m.OrganisationPolicyBlueprint.organisation_id == actor.organisation_id,
    )
    if not can_manage:
        query = query.where(m.OrganisationPolicyBlueprint.status == 'published')
    elif status is not None:
        query = query.where(m.OrganisationPolicyBlueprint.status == status)
    rows = list(db.scalars(query.order_by(m.OrganisationPolicyBlueprint.name, m.OrganisationPolicyBlueprint.id)))
    by_bp = _department_policies_for(db, actor.department_id, (row.id for row in rows))
    return {
        'blueprints': [{**record(row), 'department_adoption': _adoption_summary(row, by_bp.get(row.id, []))}
                       for row in rows],
        'can_manage': can_manage,
    }


def create_blueprint(db, actor, value) -> dict:
    require_editor(db, actor)
    value = s.OrganisationPolicyBlueprintInput.model_validate(value)
    digest = content_hash(value.rule_kind, value.definition_json)
    row = m.OrganisationPolicyBlueprint(
        organisation_id=actor.organisation_id,
        name=value.name,
        description=value.description,
        rule_kind=value.rule_kind,
        definition_json=value.definition_json,
        status='draft',
        revision=1,
        content_hash=digest,
        created_by=actor.identity_id,
        updated_by=actor.identity_id,
    )
    db.add(row)
    db.flush()
    record_event(
        db, actor, 'organisation.policy_blueprint.create',
        reason=value.reason or 'Policy blueprint created',
        target_id=row.id, target_label=row.name,
        changes={'status': (None, row.status), 'revision': (None, row.revision),
                 'content_hash': (None, row.content_hash)},
    )
    return record(row)


def update_blueprint(db, actor, blueprint_id: str, value) -> dict:
    require_editor(db, actor)
    value = s.OrganisationPolicyBlueprintUpdateInput.model_validate(value)
    row = _load(db, actor, blueprint_id)
    if value.expected_revision is not None:
        expected(row, value.expected_revision)
    require(row.status != 'archived', 'WORKFLOW_STATE', 'Archived policy blueprints cannot be revised', 409)
    digest = content_hash(value.rule_kind, value.definition_json)
    prev_status, prev_rev, prev_hash = row.status, row.revision, row.content_hash
    name_changed = row.name != value.name
    row.name = value.name
    row.description = value.description
    row.rule_kind = value.rule_kind
    row.definition_json = value.definition_json
    row.content_hash = digest
    row.revision += 1
    row.status = 'draft'
    row.updated_by = actor.identity_id
    row.updated_at = m.now()
    if row.published_revision is not None and (prev_status != row.status or name_changed):
        _refresh_adopters(db, row)
    record_event(
        db, actor, 'organisation.policy_blueprint.update',
        reason=value.reason or 'Policy blueprint revised',
        target_id=row.id, target_label=row.name,
        changes={'status': (prev_status, row.status), 'revision': (prev_rev, row.revision),
                 'content_hash': (prev_hash, row.content_hash)},
    )
    return record(row)


def publish_blueprint(db, actor, blueprint_id: str, reason: str = 'Policy blueprint published') -> dict:
    require_editor(db, actor)
    row = _load(db, actor, blueprint_id)
    require(row.status == 'draft', 'WORKFLOW_STATE', 'Only a draft policy blueprint can be published', 409)
    prev_pub_rev, prev_pub_hash = row.published_revision, row.published_content_hash
    now = m.now()
    row.status = 'published'
    row.published_revision = row.revision
    row.published_content_hash = row.content_hash
    row.published_by = actor.identity_id
    row.published_at = now
    row.updated_by = actor.identity_id
    row.updated_at = now
    if prev_pub_rev is not None:
        _refresh_adopters(db, row)
    record_event(
        db, actor, 'organisation.policy_blueprint.publish',
        reason=reason,
        target_id=row.id, target_label=row.name,
        changes={'status': ('draft', 'published'),
                 'published_revision': (prev_pub_rev, row.published_revision),
                 'published_content_hash': (prev_pub_hash, row.published_content_hash)},
    )
    return record(row)


def archive_blueprint(db, actor, blueprint_id: str, reason: str = 'Policy blueprint archived') -> dict:
    require_editor(db, actor)
    row = _load(db, actor, blueprint_id)
    require(row.status != 'archived', 'WORKFLOW_STATE', 'Policy blueprint is already archived', 409)
    prev_status = row.status
    now = m.now()
    row.status = 'archived'
    row.archived_at = now
    row.updated_by = actor.identity_id
    row.updated_at = now
    if row.published_revision is not None:
        _refresh_adopters(db, row)
    record_event(
        db, actor, 'organisation.policy_blueprint.archive',
        reason=reason,
        target_id=row.id, target_label=row.name,
        changes={'status': (prev_status, 'archived')},
    )
    return record(row)


def _adopt_payload(db, actor, blueprint: m.OrganisationPolicyBlueprint, value: s.OrganisationPolicyBlueprintAdoptInput,
                   *, existing: m.Policy | None = None) -> dict:
    definition = deepcopy(blueprint.definition_json)
    if existing is not None:
        definition['replaces_id'] = existing.id
    starts_on = value.starts_on or (existing.starts_on if existing is not None else independence.today(db, actor.department_id))
    rule = definition.get('rule') or {}
    if value.starts_on is None and rule.get('kind') == 'block_quota' and rule.get('starts_on'):
        quota_start = date.fromisoformat(str(rule['starts_on']))
        if quota_start < starts_on:
            starts_on = quota_start
    ends_on = value.ends_on if value.ends_on is not None else (existing.ends_on if existing is not None else None)
    pub_rev = blueprint.published_revision or blueprint.revision
    default_source = (
        f'Re-sync proposal from organisation policy blueprint "{blueprint.name}" (v{pub_rev})'
        if existing is not None
        else f'Adopted from organisation policy blueprint "{blueprint.name}" (v{pub_rev})'
    )
    return {
        'name': value.name or (existing.name if existing is not None else blueprint.name),
        'owner': value.owner or (existing.owner if existing is not None else 'Department'),
        'source': (value.reason or default_source)[:500],
        'starts_on': starts_on,
        'ends_on': ends_on,
        'active': True,
        'definition': definition,
    }


def preview_adopt(db, actor, blueprint_id: str, value=None) -> dict:
    from .policies import check_policy
    require_role(actor, 'coordinator', 'admin')
    value = s.OrganisationPolicyBlueprintAdoptInput.model_validate(value or {})
    blueprint = _load(db, actor, blueprint_id, preview=True)
    require(blueprint.status == 'published', 'WORKFLOW_STATE', 'Only a published policy blueprint can be adopted', 409)
    existing = _department_policies_for(db, actor.department_id, (blueprint.id,)).get(blueprint.id, [])
    primary_pair = next(((p, a) for p, a in existing if p.status == 'active'), existing[0] if existing else None)
    primary = primary_pair[0] if primary_pair is not None else None
    payload = _adopt_payload(db, actor, blueprint, value, existing=primary if primary and primary.status == 'active' else None)
    parsed = s.PolicyInput.model_validate(payload)
    lifecycle_candidate = ({**record(primary), 'definition': parsed.definition.model_dump(mode='json')}
                           if primary is not None else None)
    checked = check_policy(db, actor, parsed.definition, preview=False,
                           lifecycle_candidate=lifecycle_candidate)
    return {
        'blueprint_id': blueprint.id,
        'blueprint_name': blueprint.name,
        'blueprint_revision': blueprint.published_revision,
        'blueprint_content_hash': blueprint.published_content_hash,
        'already_adopted': bool(existing),
        'existing_policy': _adoption_summary(blueprint, existing),
        'drift': compute_blueprint_drift(_policy_with_provenance(*primary_pair), blueprint) if primary_pair is not None else None,
        'preview_policy': {
            'name': parsed.name,
            'owner': parsed.owner,
            'source': parsed.source,
            'starts_on': parsed.starts_on.isoformat(),
            'ends_on': parsed.ends_on.isoformat() if parsed.ends_on else None,
            'status': 'proposed',
            'kind': parsed.definition.rule.kind,
            'definition': parsed.definition.model_dump(mode='json'),
            'blueprint_id': blueprint.id,
            'blueprint_revision': blueprint.published_revision,
            'blueprint_content_hash': blueprint.published_content_hash,
        },
        'compatible': checked['compatible'],
        'issues': checked['issues'],
    }


def adopt_blueprint(db, actor, blueprint_id: str, value=None) -> dict:
    from .policies import create_policy
    require_role(actor, 'coordinator', 'admin')
    value = s.OrganisationPolicyBlueprintAdoptInput.model_validate(value or {})
    blueprint = _load(db, actor, blueprint_id)
    require(blueprint.status == 'published', 'WORKFLOW_STATE', 'Only a published policy blueprint can be adopted', 409)
    existing = _department_policies_for(db, actor.department_id, (blueprint.id,)).get(blueprint.id, [])
    require(not existing, 'ALREADY_ADOPTED',
            'This department already tracks this blueprint; use re-sync to propose an update', 409)
    payload = _adopt_payload(db, actor, blueprint, value)
    provenance = {
        'blueprint_id': blueprint.id,
        'blueprint_revision': blueprint.published_revision,
        'blueprint_content_hash': blueprint.published_content_hash,
    }
    created = create_policy(
        db, actor, SimpleNamespace(payload=payload),
        catalogue=(blueprint.rule_kind == 'catalogue'),
        blueprint_provenance=provenance,
    )
    record_event(
        db, actor, 'organisation.policy_blueprint.adopt',
        reason=f'Adopted policy blueprint {blueprint.name} (v{blueprint.published_revision})',
        target_id=blueprint.id, target_label=blueprint.name,
        detail={'policy_id': created['record']['id'], **provenance},
    )
    return {
        **created,
        'provenance': provenance,
        'message': 'Blueprint adopted as a proposed department rule; it is not active until independently approved.',
    }


def resync_blueprint(db, actor, blueprint_id: str, value=None) -> dict:
    from .policies import create_policy
    require_role(actor, 'coordinator', 'admin')
    value = s.OrganisationPolicyBlueprintAdoptInput.model_validate(value or {})
    blueprint = _load(db, actor, blueprint_id)
    require(blueprint.status == 'published', 'WORKFLOW_STATE', 'Only a published policy blueprint can be re-synced', 409)
    existing = _department_policies_for(db, actor.department_id, (blueprint.id,)).get(blueprint.id, [])
    active_pair = next(((p, a) for p, a in existing if p.status == 'active'), None)
    require(active_pair is not None, 'NOT_FOUND',
            'No active adopted policy found in this department for this blueprint', 404)
    active, active_adoption = active_pair
    pending_same = next((
        p for p, a in existing
        if p.status == 'proposed'
        and a.blueprint_revision == blueprint.published_revision
        and a.blueprint_content_hash == blueprint.published_content_hash
    ), None)
    require(pending_same is None, 'ALREADY_PENDING',
            'A re-sync proposal for this blueprint revision is already waiting for approval', 409)
    drift = compute_blueprint_drift(_policy_with_provenance(active, active_adoption), blueprint)
    require(drift is not None and drift['status'] != 'in_sync', 'ALREADY_IN_SYNC',
            'This department policy is already in sync with the latest published blueprint', 409)
    payload = _adopt_payload(db, actor, blueprint, value, existing=active)
    provenance = {
        'blueprint_id': blueprint.id,
        'blueprint_revision': blueprint.published_revision,
        'blueprint_content_hash': blueprint.published_content_hash,
    }
    created = create_policy(
        db, actor, SimpleNamespace(payload=payload),
        catalogue=(blueprint.rule_kind == 'catalogue'),
        blueprint_provenance=provenance,
    )
    record_event(
        db, actor, 'organisation.policy_blueprint.resync',
        reason=f'Proposed re-sync to policy blueprint {blueprint.name} (v{blueprint.published_revision})',
        target_id=blueprint.id, target_label=blueprint.name,
        detail={'policy_id': created['record']['id'], 'replaces_policy_id': active.id, **provenance},
    )
    return {
        **created,
        'replaces_policy_id': active.id,
        'provenance': provenance,
        'message': 'Re-sync proposal saved; the current rule remains active until the update is independently approved.',
    }
