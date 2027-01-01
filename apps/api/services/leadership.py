"""Read-only role context and the existing policy lifecycle's atomic ownership transfer."""
import uuid
from datetime import date
from sqlalchemy import select, tuple_
from sqlalchemy.orm import defer
from packages.contracts import schemas as s
from packages.domain import leadership
from packages.domain.rule_catalogue_migration import plan_type_leads
from packages.domain.time import aware
from packages.domain.validation import prepare_assignment_trials
from apps.api import models as m
from apps.api.auth import require_role
from apps.api.errors import require
from apps.api.serialization import record, json_value
from apps.api.snapshots import domain_snapshot, fingerprints, shift_records, snapshot_hash
from .common import scoped, history_many
from . import independence
from .planner_tools import PLANNER_ROLES, clock_projected_inputs


def ownership_id(policy_id, type_id):
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f'fmuc:lead-ownership:{policy_id}:{type_id}'))


def conversion_plan(db, actor, effective_on, *, lock=False):
    # Serialize department-wide initial ownership claims with every other claim.
    if lock:
        db.scalar(select(m.Department).where(m.Department.id == actor.department_id).with_for_update(key_share=True))
    owned = set(db.scalars(select(m.TypeLeadOwnership.assignment_type_id).where(
        m.TypeLeadOwnership.department_id == actor.department_id)))
    query = select(m.AssignmentType).where(m.AssignmentType.department_id == actor.department_id)
    rows = [record(row) for row in db.scalars(query.with_for_update() if lock else query) if row.id not in owned]
    histories = list(db.execute(select(m.DefinitionHistory.id, m.DefinitionHistory.object_id,
        m.DefinitionHistory.object_revision, m.DefinitionHistory.snapshot).where(m.DefinitionHistory.department_id == actor.department_id,
        m.DefinitionHistory.kind == 'assignment_types',
        tuple_(m.DefinitionHistory.object_id, m.DefinitionHistory.object_revision).in_(
            [(row['id'], row['revision']) for row in rows]))).mappings())
    current = {(row['id'], row['revision']): row for row in rows}
    for item in histories:
        lead = current[item['object_id'], item['object_revision']]['definition'].get('lead')
        if lead:
            saved = item['snapshot'].get('definition', {}).get('lead')
            require(saved is not None and s.TeamLead.model_validate(saved) == s.TeamLead.model_validate(lead),
                    'LEAD_HISTORY_MISMATCH', 'Retained duty type history does not match this leadership revision', 409)
    return plan_type_leads(rows, effective_on, actor.department_id, histories)


def proposal_conversion(db, actor, value, current):
    supplied = value.legacy_lead_conversion
    if value.catalogue_id != 'team_leads':
        require(supplied is None, 'SOURCE_BINDING_IMMUTABLE', 'Leadership provenance belongs to Team leads', 409)
        return None
    plan = conversion_plan(db, actor, supplied.effective_on if supplied else independence.today(db, actor.department_id), lock=True)
    if plan['legacy_lead_conversion']:
        require(current is None and supplied is not None, 'LEAD_CONVERSION_REQUIRED',
                'Preview the equivalent legacy leadership conversion with an explicit effective date first', 409)
        require(supplied.model_dump(mode='json') == plan['legacy_lead_conversion'], 'STALE_LEAD_CONVERSION',
                'Duty type leadership changed; preview the conversion again', 409)
        expected = s.CatalogueRule(kind='catalogue', id='team_leads', catalogue_version=value.catalogue_version,
                                  lines=plan['lines']).model_dump(mode='json')['lines']
        require(value.on and not value.settings and [line.model_dump(mode='json') for line in value.lines] == expected,
                'LEAD_CONVERSION_CHANGED', 'The first conversion must preserve every legacy leadership line exactly', 409)
        return plan['legacy_lead_conversion']
    previous = current.definition.get('legacy_lead_conversion') if current else None
    require(supplied is None or supplied.model_dump(mode='json') == previous,
            'SOURCE_BINDING_IMMUTABLE', 'Approved leadership provenance cannot be changed', 409)
    return previous


def activate_conversion(db, actor, policy):
    manifest = policy.definition.get('legacy_lead_conversion')
    if not manifest or policy.definition.get('merged_ids') or policy.definition.get('replaces_id'):
        return
    plan = conversion_plan(db, actor, manifest['effective_on'], lock=True)
    require(plan['legacy_lead_conversion'] == manifest, 'STALE_LEAD_CONVERSION',
            'Duty type leadership changed since proposal; propose the conversion again', 409)
    sources = manifest['sources']
    types = {row.id: row for row in db.scalars(select(m.AssignmentType).where(
        m.AssignmentType.department_id == actor.department_id, m.AssignmentType.id.in_([s['type_id'] for s in sources])))}
    # Receipts reference real immutable history even inside bulk's otherwise deferred history path.
    missing = [('assignment_types', types[source['type_id']], 'Legacy leadership retained for approved Rules ownership')
               for source in sources if source['source_history_id'] is None]
    if missing:
        history_many(db, actor, missing, immediate=True)
        db.flush()
    histories = dict(db.execute(select(m.DefinitionHistory.object_id, m.DefinitionHistory.id).where(
        m.DefinitionHistory.department_id == actor.department_id, m.DefinitionHistory.kind == 'assignment_types',
        tuple_(m.DefinitionHistory.object_id, m.DefinitionHistory.object_revision).in_(
            [(s['type_id'], s['type_revision']) for s in sources]))).all())
    db.add_all([m.TypeLeadOwnership(id=ownership_id(policy.id, source['type_id']), department_id=actor.department_id,
        assignment_type_id=source['type_id'], source_type_revision=source['type_revision'],
        source_history_id=histories[source['type_id']], source_lead_hash=source['lead_hash'],
        initial_policy_id=policy.id, initial_line_id=source['destination_line_id'],
        effective_on=date.fromisoformat(manifest['effective_on'])) for source in sources])
    db.flush()


def lead_context(db, actor, workspace_id, value: s.LeadContextInput) -> s.LeadContext:
    require_role(actor, *PLANNER_ROLES)
    workspace = scoped(db, m.Workspace, workspace_id, actor, options=(
        defer(m.Workspace.validation), defer(m.Workspace.review_snapshot)))
    typ = scoped(db, m.AssignmentType, value.shift.assignment_type_id, actor)
    scoped(db, m.Location, value.shift.location_id, actor)
    # The input fingerprint only binds context_hash. Read the compact stored-check/fingerprint projection first so
    # warm reads skip loading every session, external schedule and input manifest.
    current = None if clock_projected_inputs(db, workspace) else fingerprints(
        db, [workspace], reload=False, rebuild=lambda _workspace: False).get(workspace.id)
    # domain_snapshot applies the shared live-safety overlay for draft qualification.
    if current is not None:
        if value.shift_id is not None:
            shift_row = db.scalar(select(m.Shift).where(m.Shift.id == value.shift_id, m.Shift.workspace_id == workspace.id))
            require(shift_row is not None, 'NOT_FOUND', 'Session not found in this rota', 404)
            own_records = shift_records(db, [shift_row])
        else:
            own_records = []
        from .workspace_reads import cached_shared_inputs
        org = db.get(m.Organisation, actor.organisation_id)
        data = domain_snapshot(db, workspace, own_shifts=own_records,
                               shared_inputs=cached_shared_inputs(db, org),
                               include_fairness=False, include_objectives=False,
                               include_manifest=False, include_external=False)
    else:
        data = domain_snapshot(db, workspace, include_manifest=True)
    fingerprint = data['fingerprint'] if current is None else current
    services = {ident for ident, row in data['services'].items() if row['department_id'] == actor.department_id}
    require(set(value.shift.service_ids) <= services, 'NOT_FOUND', 'Service not found in this department', 404)
    old = next((row for row in data['shifts'] if row['id'] == value.shift_id and row['id'] in data['focus_ids']), None)
    require(value.shift_id is None or old is not None, 'NOT_FOUND', 'Session not found in this rota', 404)
    shift = {**(old or {}), **value.shift.model_dump(mode='json'),
             'id': value.shift_id or str(uuid.uuid5(uuid.NAMESPACE_URL, workspace.id + snapshot_hash(value.shift.model_dump(mode='json')))), 'department_id': actor.department_id,
             'type_revision': old['type_revision'] if old and old['assignment_type_id'] == typ.id else typ.revision,
             'type_snapshot': old['type_snapshot'] if old and old['assignment_type_id'] == typ.id else record(typ)}
    # Only a recorded attendee can be shown after leaving the department.
    ids = list(dict.fromkeys(value.person_ids))
    members = {row['person_id'] for row in data['memberships'] if row['department_id'] == actor.department_id}
    participation = {p['person_id']: p for p in shift['participants']}
    recorded = {p['person_id'] for p in old['participants']} if old and workspace.status == 'draft' else set()
    require(set(ids).union(participation) <= members | recorded.intersection(participation),
            'NOT_FOUND', 'Person not found in this department', 404)
    a, b = aware(shift['start']), aware(shift['end'])
    data = prepare_assignment_trials(data)
    leadership.prepare(data)
    rows = leadership.segments(data, shift, a, b, people=members)
    segments = []
    for lo, hi, rules in rows:
        lead = leadership.summary(data, shift, lo, hi)
        segments.append({'start': lo, 'end': hi, 'enabled': bool(lead),
            'minimum': lead['minimum'] if lead else 0, 'maximum': lead['maximum'] if lead else None,
            'continuity': lead['continuity'] if lead else 'continuous',
            'sources': [leadership.source(rule) for rule in rules],
            'contradictory_bounds': bool(lead and lead['maximum'] is not None and lead['minimum'] > lead['maximum']),
            'empty_pool': bool(rules and not any(all(leadership.matches(data, pid, shift, rule, lo, hi)
                                                   for rule in rules) for pid in members))})
    people = []
    # A former member contributes neither coverage nor dates to other attendees' answers.
    lead_shift = {**shift, 'participants': [p for p in shift['participants'] if p['person_id'] in members]}
    boundaries = leadership.lead_order_boundaries(data, lead_shift)
    order_failures = leadership.proposed_order_failures(data, lead_shift, boundaries)
    for pid in ids:
        person = participation.get(pid)
        candidate = person or {'person_id': pid, 'start': shift['start'], 'end': shift['end']}
        failures = leadership.nomination_failures(data, lead_shift, candidate, boundaries=boundaries,
            existing_order=order_failures if person else None, member=pid in members)
        people.append({'person_id': pid, 'can_lead': not failures, 'failures': failures})
    context = {'workspace_revision': workspace.revision, 'input_revision': data['organisation']['input_revision'],
               'segments': json_value(segments), 'people': json_value(people)}
    return s.LeadContext(**context, context_hash=snapshot_hash({'context': context, 'shift': shift,
                                                              'fingerprint': fingerprint}))


def qualified_lead_marks(db, department_id, shifts, *, publications=None, workspace_id=None):
    """Clear `team_lead` on duties whose named lead no longer qualifies under the rota check rule.

    Only duties with at least one `team_lead` participant incur any snapshot work.
    Never mutates `shifts`, stored assignments, or publication snapshots.
    """
    from packages.domain.recurrence import inactive
    if not any(not inactive(shift) and any(p.get('team_lead') for p in shift.get('participants', ()))
               for shift in shifts):
        return shifts
    department = db.get(m.Department, department_id)
    if department is None:
        return shifts
    organisation = db.get(m.Organisation, department.organisation_id)
    if organisation is None:
        return shifts
    by_workspace = {}
    for index, shift in enumerate(shifts):
        if inactive(shift) or not any(p.get('team_lead') for p in shift.get('participants', ())):
            continue
        wid = shift.get('workspace_id') or workspace_id
        if wid:
            by_workspace.setdefault(wid, []).append((index, shift))
    if not by_workspace:
        return shifts
    workspaces = {row.id: row for row in db.scalars(
        select(m.Workspace).where(
            m.Workspace.department_id == department_id,
            m.Workspace.id.in_(list(by_workspace)),
        ).options(defer(m.Workspace.validation), defer(m.Workspace.review_snapshot))
    )}
    if not workspaces:
        return shifts
    pub_by_workspace = {pub.workspace_id: pub for pub in (publications or ())}
    missing_pubs = [wid for wid, ws in workspaces.items()
                    if ws.status == 'superseded' and wid not in pub_by_workspace]
    if missing_pubs:
        for pub in db.scalars(select(m.Publication).where(
                m.Publication.department_id == department_id,
                m.Publication.workspace_id.in_(missing_pubs))):
            pub_by_workspace[pub.workspace_id] = pub
    from .workspace_reads import cached_shared_inputs
    shared = cached_shared_inputs(db, organisation)
    updated = list(shifts)
    for wid, items in by_workspace.items():
        workspace = workspaces.get(wid)
        if workspace is None:
            continue
        ws_shifts = [shift for _, shift in items]
        operational = workspace.status in ('published', 'superseded')
        data = domain_snapshot(
            db, workspace, operational=operational,
            own_shifts=ws_shifts,
            shared_inputs=shared,
            include_fairness=False, include_objectives=False,
            include_manifest=False, include_external=False,
        )
        # Superseded publications are not loaded as own_publication by domain_snapshot;
        # restore their issued leadership policies and ownership receipts when present.
        if workspace.status == 'superseded':
            pub = pub_by_workspace.get(wid)
            evidence = (pub.snapshot or {}).get('leadership') if pub is not None else None
            if (isinstance(evidence, dict) and evidence.get('format') == 1
                    and evidence.get('workspace_id') == workspace.id):
                data = {
                    **data,
                    'type_lead_ownership': json_value(evidence['type_lead_ownership']),
                    'policies': [p for p in data['policies']
                                 if p['definition']['rule']['kind'] != 'team_lead_requirement'
                                 and p['definition']['rule'].get('id') != 'team_leads']
                                + json_value(evidence['policies']),
                }
        checked = leadership.with_qualified_lead_marks(data, ws_shifts)
        for (index, _), projected in zip(items, checked):
            updated[index] = projected
    return updated
