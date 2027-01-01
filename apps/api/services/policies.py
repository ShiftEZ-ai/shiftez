import time
import uuid
from datetime import time as clock_time

from .workspace_access import shared_clause
from bisect import bisect_right
from datetime import date, timedelta
from itertools import chain
import re
from types import SimpleNamespace as Line

from sqlalchemy import Integer, String, and_, cast, func, literal, literal_column, null, or_, select, tuple_, union_all
from sqlalchemy.orm import aliased
from packages.contracts import schemas as s
from packages.domain.conditions import (TAG_FIELDS, absolute_values, tag_scope, with_tags, check_definition_count_budget,
                                        scope_applies)
from packages.domain.validation import evaluate, finding_observations
from packages.domain.feasibility import unchanged_input_issues
from packages.domain.solver_rules import definition_issues, COMPILER_VERSION
from packages.domain.rule_map import numeric_limit
from packages.domain.rule_lines import (cross_policy_rule_findings, mandatory_safety_copies,
                                        trainee_place_editor_definition, weakens_safety_rules, tier)
from packages.domain.rule_serialization import stored_definition
from apps.api import models as m
from apps.api.auth import department_person, require_catalogue_read, require_role, person_access, current_roles
from apps.api.errors import require
from apps.api.serialization import CHECK_SUMMARY, record, records_many, json_value
from apps.api.snapshots import (DomainSnapshot, domain_snapshot, feasibility_fingerprints,
                                snapshot_hash, snapshot_inputs, tag_data)
from .common import scoped, expected, bump_inputs, history, history_many, history_version
from .date_sets import check_policy_references
from .reviews import person_key
from . import common, independence, rule_numbers

ACTIVATION_PHASES = (
    'receipts',
    'feasibility_fingerprints',
    'policy_impact',
    'compile',
    'validation',
    'serialized_writer',
)


def activation_phase_timings(db):
    """Return the ordered, monotonic activation timings carried by a command."""
    existing = db.info.get('_activation_phase_timings') or {}
    timings = {name: existing.get(name, 0.0) for name in ACTIVATION_PHASES}
    db.info['_activation_phase_timings'] = timings
    return timings


def _activation_phase(db, name, function, *args, **kwargs):
    if not db.info.get('_activation_timing'):
        return function(*args, **kwargs)
    started = time.monotonic()
    try:
        return function(*args, **kwargs)
    finally:
        activation_phase_timings(db)[name] += time.monotonic() - started


def policy_versions(db, actor, rows):
    """Approval labels on policy versions; absent historical evidence stays unknown."""
    from packages.domain.conditions import effective_severity

    if not rows:
        return []
    ids = {row['id'] for row in rows}
    identity_ids = {row[key] for row in rows for key in ('approved_by', 'created_by') if row.get(key)}
    markers = {row['id']: match[1] for row in rows if (match := re.search(r'; archive ([0-9a-f]{64})', row.get('source') or ''))}
    v2_ids = {row['id'] for row in rows if row.get('_v2_source')}
    # Keep all policy-version provenance in one batched UNION ALL read. The
    # adoption arm carries immutable blueprint provenance alongside the origin
    # source-mapping, archive, and identity arms.
    arms = [select(
        literal('m').label('k'), m.SourceMapping.target_id.label('v1'),
        cast(null(), String(36)).label('v2'), cast(null(), String(255)).label('v3'),
        cast(null(), String(64)).label('v4')).where(
        m.SourceMapping.department_id == actor.department_id,
        m.SourceMapping.target_kind == 'policies', m.SourceMapping.target_id.in_(ids))]
    if markers:
        arms.append(select(
            literal('a').label('k'), m.ReferenceImport.archive_sha256.label('v1'),
            cast(null(), String(36)).label('v2'), cast(null(), String(255)).label('v3'),
            cast(null(), String(64)).label('v4')).where(
            m.ReferenceImport.department_id == actor.department_id,
            m.ReferenceImport.archive_sha256.in_(set(markers.values()))))
    if not v2_ids and identity_ids:
        arms.append(select(
            literal('i').label('k'), m.Identity.id.label('v1'),
            m.Identity.display_name.label('v2'), m.Identity.issuer.label('v3'),
            cast(null(), String(64)).label('v4')).where(m.Identity.id.in_(identity_ids)))
    arms.append(select(
        literal('p').label('k'), m.PolicyBlueprintAdoption.policy_id.label('v1'),
        m.PolicyBlueprintAdoption.blueprint_id.label('v2'),
        cast(m.PolicyBlueprintAdoption.blueprint_revision, String(255)).label('v3'),
        m.PolicyBlueprintAdoption.blueprint_content_hash.label('v4')).where(
        m.PolicyBlueprintAdoption.department_id == actor.department_id,
        m.PolicyBlueprintAdoption.policy_id.in_(ids)))
    mapped, archives, identities, adoptions = set(), set(), {}, {}
    for kind, v1, v2, v3, v4 in db.execute(arms[0] if len(arms) == 1 else union_all(*arms)):
        if kind == 'm':
            mapped.add(v1)
        elif kind == 'a':
            archives.add(v1)
        elif kind == 'i':
            identities[v1] = (v2, v3)
        else:
            adoptions[v1] = {
                'blueprint_id': v2,
                'blueprint_revision': int(v3),
                'blueprint_content_hash': v4,
            }
    evidence, revisions, reasons, previous, stamps = {}, {}, {}, {}, {}
    H = m.DefinitionHistory
    histories = list(db.execute(select(
            H.object_id, H.object_revision, H.actor_id, H.created_at, H.snapshot['approved_by'].as_string(),
            H.snapshot['status'].as_string(), H.reason, H.snapshot['approval_transition'].as_boolean()).where(
            H.department_id == actor.department_id, H.kind == 'policy', H.object_id.in_(ids))
            .order_by(H.object_revision, H.created_at, H.id)))
    # Older conversion destinations were created active; their reviewed conversion proves that exact initial version.
    converted = {row['id'] for row in rows if row.get('source') == 'Rule catalogue v2 department conversion'}
    first = {}
    for item in histories:
        first.setdefault(item[0], item)
    unproven = {ident for ident, (_, revision, by, _, saved_by, status, _, transition) in first.items()
                if ident in converted and revision == 1 and status == 'active' and by == saved_by and transition is not True}
    pins = {(pin['policy_id'], pin['revision']) for row in rows if row['id'] in unproven
            for line in row['definition']['rule'].get('lines', [])
            for pin in line.get('source_bindings', {}).values()}
    conversions = {}
    if pins:
        B, C = m.RuleSourceBinding, m.CatalogueConversion
        for destinations, by, at in db.execute(select(B.data['destinations'], C.approved_by, C.approved_at)
                .join(C, C.id == B.migration_proposal_id).where(B.department_id == actor.department_id,
                    C.department_id == actor.department_id, C.status.in_(('active', 'retired')),
                    C.approved_by.is_not(None), C.approved_at.is_not(None),
                    tuple_(B.source_policy_id, B.source_revision).in_(pins))):
            for destination in destinations:
                if destination['kind'] == 'policy' and destination['id'] in unproven:
                    conversions[(destination['id'], 1, by)] = json_value(at)
    # A v2 source row is a projection, so its copied approved_by belongs to the
    # retired v1 source. Resolve its own conversion or fact approval instead.
    fact_approvals = {}
    if v2_ids:
        fact_rows = db.scalars(select(m.SchedulingFact).where(
            m.SchedulingFact.department_id == actor.department_id, m.SchedulingFact.id.in_(v2_ids)))
        fact_approvals.update({fact.id: (fact.approved_by, json_value(fact.approved_at)) for fact in fact_rows})
    conversion_approvals = {}
    if v2_ids:
        B, C = m.RuleSourceBinding, m.CatalogueConversion
        for source_id, by, at in db.execute(select(B.source_policy_id, C.approved_by, C.approved_at)
                .join(C, C.id == B.migration_proposal_id).where(
                    B.department_id == actor.department_id, C.department_id == actor.department_id,
                    C.status.in_(('active', 'retired')), B.source_policy_id.in_(v2_ids),
                    C.approved_by.is_not(None), C.approved_at.is_not(None))
                .order_by(C.approved_at.desc(), C.id.desc())):
            conversion_approvals.setdefault(source_id, (by, json_value(at)))
    if v2_ids:
        identity_ids.update(by for by, _ in fact_approvals.values() if by)
        identity_ids.update(by for by, _ in conversion_approvals.values() if by)
        if identity_ids:
            identities = {id_: (name, issuer) for id_, name, issuer in db.execute(select(
                m.Identity.id, m.Identity.display_name, m.Identity.issuer).where(m.Identity.id.in_(identity_ids)))}
    for policy_id, revision, by, at, saved_by, status, reason, transition in histories:
        reasons.setdefault(policy_id, reason)
        prior = previous.get(policy_id)
        preserved = transition is False or (transition is not True and reason in {
            'Source retained before catalogue conversion', 'Original definition retained before private metadata repair'})
        approved = (status == 'active' and saved_by and by == saved_by and not preserved
                    and (transition is True or prior == (revision - 1, 'proposed', None)))
        converted_at = conversions.get((policy_id, revision, saved_by))
        if approved or converted_at:
            stamps[policy_id] = converted_at or json_value(at)
        elif prior is None or prior[2] != saved_by:
            stamps[policy_id] = None
        previous[policy_id] = (revision, status, saved_by)
        revisions.setdefault(policy_id, []).append(revision)
        evidence.setdefault(policy_id, []).append((saved_by, stamps.get(policy_id)))
    overtime_offers = [row for row in rows if row.get('status') == 'active' and row.get('active', True)
                       and row['definition']['rule'].get('kind') == 'allocation_overtime'
                       and (row['definition']['rule'].get('required_policy_ids') or [])]
    overtime_in_force = None
    if overtime_offers:
        from apps.api.snapshots import _snapshot_policy_where, scheduling_sources
        from packages.domain.generation import overtime_authority
        needed = {pid for row in overtime_offers for pid in row['definition']['rule'].get('required_policy_ids') or []}
        binding_where = scheduling_sources([actor.department_id])['source_bindings'][1]
        reachable = _snapshot_policy_where(db, [actor.department_id], binding_where)
        dept_policies = [record(p) for p in db.scalars(select(m.Policy).where(
            m.Policy.department_id == actor.department_id,
            or_(reachable, and_(m.Policy.status == 'retired', m.Policy.id.in_(needed)))))]
        if any(p['kind'] == 'catalogue' for p in dept_policies):
            from .scoring_defaults import seeded_rows
            dept_policies = seeded_rows(db, dept_policies)
        source_bindings = [record(b) for b in db.scalars(select(m.RuleSourceBinding).where(binding_where))]
        inputs = {'policies': dept_policies, 'source_bindings': source_bindings}
        authority, _ = overtime_authority(inputs, inputs, actor.department_id, ())
        overtime_in_force = {pin for entry in authority for pin in entry['pins']}
    blueprint_ids = {adoption['blueprint_id'] for adoption in adoptions.values()}
    blueprints = {}
    compute_drift = None
    if blueprint_ids and getattr(actor, 'organisation_id', None):
        from .org_blueprints import compute_blueprint_drift as compute_drift
        blueprints = {bp.id: bp for bp in db.scalars(select(m.OrganisationPolicyBlueprint).where(
            m.OrganisationPolicyBlueprint.organisation_id == actor.organisation_id,
            m.OrganisationPolicyBlueprint.id.in_(blueprint_ids)))}
    result = []
    for row in rows:
        at = None
        approval_by = row.get('approved_by')
        index = bisect_right(revisions.get(row['id'], []), row['revision']) - 1
        if index >= 0 and row.get('approved_by'):
            saved_by, stamp = evidence[row['id']][index]
            at = stamp if saved_by == row['approved_by'] else None
        if row.get('_v2_source'):
            approval_by, at = fact_approvals.get(row['id'], conversion_approvals.get(row['id'], (None, None)))
        imported = (row['id'] in mapped or identities.get(row.get('created_by'), ('', ''))[1] == 'urn:fmuc:reference-import'
                    or markers.get(row['id']) in archives)
        reason = ('Grouped imported requirements for review.' if row['definition'].get('merged_ids') else
                  'Imported scheduling requirement for review.') if imported else reasons.get(row['id'], row.get('source'))
        definition = row['definition']
        stored = definition.get('severity', 'mandatory')
        severity = effective_severity(definition['rule']['kind'], stored)
        required_overtime = (definition['rule'].get('required_policy_ids') or []
                             if overtime_in_force is not None and row.get('status') == 'active'
                             and row.get('active', True) and definition['rule'].get('kind') == 'allocation_overtime'
                             else None)
        adoption = adoptions.get(row['id'])
        provenance_row = {**row, **adoption} if adoption else row
        drift = (compute_drift(provenance_row, blueprints.get(adoption['blueprint_id']))
                 if compute_drift and adoption else None)
        result.append({**provenance_row, 'definition': trainee_place_editor_definition(definition),
                       'approved_by_name': identities.get(approval_by, (None, None))[0],
                       'approved_at': at, 'reason': reason,
                       **({'blueprint_drift': drift} if drift is not None else {}),
                       **({'overtime_missing_limits': [i for i in required_overtime if i not in overtime_in_force]}
                          if required_overtime else {}),
                       **({'effective_severity': severity, 'severity_reason': s.SAFETY_MANDATORY_REASON}
                          if severity != stored else {})})
    return result


def policies_with_status(db, actor, *statuses):
    """Read lifecycle state after earlier transitions, including unflushed batch writes."""
    rows = dict.fromkeys([*db.scalars(select(m.Policy).where(m.Policy.department_id == actor.department_id,
                                                           m.Policy.status.in_(statuses))),
                          *(p for p in set(db.new) | set(db.dirty) if isinstance(p, m.Policy))])
    return [p for p in rows if p not in db.deleted and p.department_id == actor.department_id and p.status in statuses]


def advance_revision(db, policy):
    """Carry unchanged seeded lines into the stored definition before advancing their bound revision."""
    advance_revisions(db, [policy])


def advance_revisions(db, policies):
    """advance_revision for each of them, with one read of their seeded lines."""
    catalogue = [policy for policy in policies if policy.kind == 'catalogue']
    if catalogue:
        from .scoring_defaults import seeded_rows
        for policy, row in zip(catalogue, seeded_rows(db, [record(policy) for policy in catalogue]), strict=True):
            policy.definition = row['definition']
    for policy in policies:
        policy.revision += 1


def effective_source(db, actor, policy):
    """Resolve a converted identity from approved destinations for existing rule-reference commands."""
    return effective_sources(db, actor, [policy])[policy.id]


def effective_sources(db, actor, policies):
    """Resolve a source collection with one scheduling snapshot and one binding expansion."""
    require_catalogue_read(actor, 'policies')
    from apps.api.snapshots import scheduling_inputs
    from packages.domain.rule_lines import bound_policies
    context = scheduling_inputs(db, [actor.department_id])
    bound = {b['source_policy_id'] for b in context['source_bindings']}
    if not any(p.id in bound for p in policies):
        from packages.domain.rule_lines import seeded_policies
        return {p['id']: p for p in seeded_policies([record(p) for p in policies], context['policy_seed_lines'])}
    rows = [record(p) for p in db.scalars(select(m.Policy).where(m.Policy.department_id == actor.department_id))]
    effective = {p['id']: p for p in bound_policies(rows, context)}
    return {p.id: effective.get(p.id, {**record(p), 'status': 'retired', 'active': False}) for p in policies}


def condition_reference_rows(db, actor, tree, tags=True, *, reference_rows=None):
    """Resolve a union once; callers retain the rows and authorize references in their original order."""
    from .planning import chunks
    classes = {"person_ids": m.Person, "usual_assignee_ids": m.Person, "category_ids": m.Category,
               "capability_ids": m.Capability, "programme_ids": m.Programme,
               "rotation_type_ids": m.RotationType, "cohort_ids": m.Cohort, "service_ids": m.Service, "eligible_service_ids": m.Service,
               "location_ids": m.Location,
               "assignment_type_ids": m.AssignmentType, "date_set_ids": m.DateSet}
    lines = list(tree.conditions) if tree else []
    for line in lines:
        if isinstance(line, s.Conditions):
            lines.extend(line.conditions)
    references = [(line, absolute_values(line) or [], classes[line.field]) for line in lines
                  if not isinstance(line, s.Conditions) and line.field in classes]
    reference_rows = {} if reference_rows is None else reference_rows
    identifiers = {}
    for line, values, cls in references:
        identifiers.setdefault(cls, set()).update(values)
        if tags and line.field in TAG_FIELDS:
            identifiers.setdefault(m.Tag, set()).update(values)
    for cls, values in identifiers.items():
        rows = reference_rows.setdefault(cls, {})
        missing = set(values) - rows.keys()
        if missing:
            # Keep fetched objects alive across expanded lines; the ORM identity map holds weak references.
            rows.update(dict.fromkeys(missing))
            for group in chunks(sorted(missing)):
                query = select(cls).where(cls.id.in_(group))
                if cls is m.Person:
                    query = query.where(department_person(actor.organisation_id, actor.department_id))
                rows.update((row.id, row) for row in db.scalars(query))
    return references, reference_rows


def condition_references(db, actor, tree, tags=True, *, reference_rows=None):
    """Every record a condition tree names belongs to this department (rule scopes, who may lead)."""
    referenced, reference_rows = condition_reference_rows(db, actor, tree, tags, reference_rows=reference_rows)
    for line, values, cls in referenced:
        for rid in values:
            tag = reference_rows[m.Tag].get(rid) if tags and line.field in TAG_FIELDS else None
            if tag is not None and tag.department_id == actor.department_id:
                scoped(db, m.Tag, rid, actor)
                # A tag stands for its members of the line's kind (conditions.with_tags).
                require(TAG_FIELDS[line.field] in (tag.labels or []), "TAG_KIND",
                        f"The tag {tag.name} does not label {TAG_FIELDS[line.field].replace('_', ' ')}")
                continue
            scoped(db, cls, rid, actor, department_people=reference_rows.get(m.Person))
        if line.field == 'date_set_ids':
            from .date_sets import references
            references(db, actor, values, line.entry_names, op=line.op)


def _accounting_calendar_reference(db, actor, ident, reference_rows):
    from .accounting_calendars import visible
    if m.AccountingCalendar not in reference_rows:
        reference_rows[m.AccountingCalendar] = set(db.scalars(visible(
            actor.organisation_id, actor.department_id).with_only_columns(m.AccountingCalendar.id)))
    require(ident in reference_rows[m.AccountingCalendar], 'NOT_FOUND', 'Calendar not found', 404)


def rule_line_references(db, actor, line, *, reference_rows=None):
    """Validate direct date-set and accounting-calendar references on a catalogue or fact RuleLine."""
    reference_rows = {} if reference_rows is None else reference_rows
    get = line.get if isinstance(line, dict) else lambda key: getattr(line, key, None)
    date_set_ids = [*(get('include_date_set_ids') or ()), *(get('exclude_date_set_ids') or ())]
    if date_set_ids:
        condition_references(db, actor, Line(conditions=[
            Line(field='date_set_ids', values=date_set_ids, entry_names=[], op='any')]),
            reference_rows=reference_rows)
    if ident := get('accounting_calendar_id'):
        _accounting_calendar_reference(db, actor, ident, reference_rows)


def policy_references(db, actor, definition, *, reference_rows=None):
    reference_rows = {} if reference_rows is None else reference_rows
    if isinstance(definition.rule, s.BlockQuota) and (ident := definition.rule.accounting_calendar_id):
        _accounting_calendar_reference(db, actor, ident, reference_rows)
    elif isinstance(definition.rule, s.CatalogueRule):
        for line in definition.rule.lines:
            rule_line_references(db, actor, line, reference_rows=reference_rows)
    scope = definition.scope
    # Role-equivalence evidence is stored inside the policy definition, so every
    # referenced tenant record must be checked before the JSON can be persisted.
    for equivalence in definition.role_equivalence_policies:
        scoped(db, m.Category, equivalence.target_rank_id, actor)
        for service_id in equivalence.service_ids:
            scoped(db, m.Service, service_id, actor)
        for duty_type_id in equivalence.duty_type_ids:
            scoped(db, m.AssignmentType, duty_type_id, actor)
        for location_id in equivalence.location_ids:
            scoped(db, m.Location, location_id, actor)
        source = equivalence.source_evidence
        for category_id in source.category_ids:
            scoped(db, m.Category, category_id, actor)
        for capability_id in source.capability_ids:
            scoped(db, m.Capability, capability_id, actor)
        if source.conditions is not None:
            condition_references(db, actor, source.conditions, reference_rows=reference_rows)
        if source.tags:
            rows = list(db.scalars(select(m.Tag).where(
                m.Tag.department_id == actor.department_id,
                func.lower(m.Tag.name).in_({tag.lower() for tag in source.tags}))))
            require({row.name.lower() for row in rows} == {tag.lower() for tag in source.tags}, 'NOT_FOUND',
                    'Record not found', 404)
    direct_people = []
    if isinstance(definition.rule, s.AllocationPreference):
        direct_people = definition.rule.supervisor_ids
        condition_references(db, actor, definition.rule.supervisor_conditions, reference_rows=reference_rows)
    elif isinstance(definition.rule, s.MinimumCover):
        direct_people = definition.rule.when_person_ids
    elif isinstance(definition.rule, s.TogetherApart):
        direct_people = definition.rule.person_ids
    elif isinstance(definition.rule, s.BalanceGoal):
        direct_people = list(definition.rule.person_amounts)
    if direct_people:
        condition_reference_rows(db, actor, Line(conditions=[Line(field="person_ids", values=direct_people)]),
                                 tags=False, reference_rows=reference_rows)
        for person_id in direct_people:
            scoped(db, m.Person, person_id, actor, department_people=reference_rows[m.Person])
    if isinstance(definition.rule, s.MinimumCover):
        condition_references(db, actor, definition.rule.when_conditions, reference_rows=reference_rows)
        condition_references(db, actor, definition.rule.credit_conditions, reference_rows=reference_rows)
    if isinstance(definition.rule, (s.MinimumCover, s.TeamLeadRequirement)):
        for tree in definition.rule.selection_order:
            condition_references(db, actor, tree, reference_rows=reference_rows)
    if isinstance(definition.rule, s.SupervisionContinuity):
        condition_references(db, actor, definition.rule.supervisor_conditions, reference_rows=reference_rows)
    if isinstance(definition.rule, (s.StaffingCombinations, s.DutyAlternation)):
        for tree in (definition.rule.groups if isinstance(definition.rule, s.StaffingCombinations)
                     else definition.rule.priority_groups):
            condition_references(db, actor, tree, reference_rows=reference_rows)
    if isinstance(definition.rule, s.BalanceGoal):
        condition_references(db, actor, definition.rule.partners, reference_rows=reference_rows)
        condition_references(db, actor, definition.rule.within, reference_rows=reference_rows)
        # Ranked fair turn tiers name people, ranks and other records like any scope: this department's only.
        for tier in definition.rule.tiers or ():
            condition_references(db, actor, tier, reference_rows=reference_rows)
        for type_id in definition.rule.assignment_type_ids:
            scoped(db, m.AssignmentType, type_id, actor)
        for service_id in definition.rule.service_ids:
            scoped(db, m.Service, service_id, actor)
    if isinstance(definition.rule, s.AllocationOvertime):
        from packages.domain.conditions import active_rules
        for policy_id in definition.rule.required_policy_ids:
            source = record(scoped(db, m.Policy, policy_id, actor))
            # Admission checks the referenced limit's kind; its actual on/off state still gates overtime at evaluation.
            if source['definition']['rule']['kind'] == 'catalogue':
                source = {**source, 'definition': {**source['definition'], 'rule': {**source['definition']['rule'], 'on': True}}}
            limits = active_rules([{**source, 'status': 'active', 'active': True}], overrides=False)
            require(any(cap['id'] == policy_id and cap['definition']['severity'] == 'mandatory' and (
                        cap['definition']['rule']['kind'] == 'block_quota' and cap['definition']['rule']['comparison'] in ('maximum', 'range')
                        or cap['definition']['rule']['kind'] in {'forbidden_transition', 'max_consecutive_weekends'}) for cap in limits),
                    'OVERTIME_CAP_REQUIRED', 'Required policies must be mandatory maximum quotas, duty-transition or consecutive-weekend restrictions')
    if definition.workspace_id:
        workspace = scoped(db, m.Workspace, definition.workspace_id, actor)
        from .workspace_access import access_record
        require(access_record(db, workspace)['purpose'] != 'sandbox', 'SANDBOX_RULE_ADJUSTMENT_ONLY',
                'Use a rota-only adjustment to experiment in a sandbox', 409)
    condition_references(db, actor, scope.conditions, reference_rows=reference_rows)
    # The flat scope fields read as condition lines: the same records, and a department tag where a line may name one
    # (a catalogue line's who or where naming a #tag is written to a flat field).
    flat = [Line(field=f, values=getattr(scope, f)) for f in ("person_ids", "category_ids", "service_ids", "capability_ids")] + [
        Line(field=f + "s", values=[getattr(scope, f)]) for f in ("person_id", "category_id", "service_id", "location_id", "programme_id",
                                                                   "rotation_type_id", "assignment_type_id") if getattr(scope, f)]
    condition_references(db, actor, Line(conditions=flat), reference_rows=reference_rows)
    if isinstance(definition.rule, (s.MaximumParticipants, s.SupervisionLimit)):
        for category_id in definition.rule.overflow_category_ids:
            scoped(db, m.Category, category_id, actor)
    if isinstance(definition.rule, s.SupervisionLimit):
        for category_id in definition.rule.trainee_category_ids:
            scoped(db, m.Category, category_id, actor)
    if isinstance(definition.rule, (s.BlockQuota, s.DutyRun)):
        for type_id in definition.rule.assignment_type_ids:
            scoped(db, m.AssignmentType, type_id, actor)
    if isinstance(definition.rule, s.ShiftSuccession):
        for type_id in definition.rule.type_order + definition.rule.from_type_ids + definition.rule.to_type_ids:
            scoped(db, m.AssignmentType, type_id, actor)
    if isinstance(definition.rule, s.HandoverOverlap):
        scoped(db, m.Service, definition.rule.service_id, actor)
        scoped(db, m.AssignmentType, definition.rule.from_type_id, actor)
        scoped(db, m.AssignmentType, definition.rule.to_type_id, actor)
    if isinstance(definition.rule, s.TravelBuffer):
        scoped(db, m.Location, definition.rule.from_location_id, actor)
        scoped(db, m.Location, definition.rule.to_location_id, actor)
    if isinstance(definition.rule, s.ForbiddenTransition):
        for type_id in definition.rule.from_type_ids + definition.rule.to_type_ids:
            scoped(db, m.AssignmentType, type_id, actor)
    for attr in ('from_where', 'to_where', 'adjust_when', 'first_where', 'second_where'):
        condition_references(db, actor, getattr(definition.rule, attr, None), reference_rows=reference_rows)
    # Keep the complete reference union alive while scoped() applies the usual
    # organisation/department checks in each line's original order.
    chosen = [row.settings or s.LineSettings() for row in definition.per_person]
    # Every person, rank and rule a line names, its own settings included.
    line_people = [([row.person_id] if row.person_id else []) + (own.when_person_ids or []) + (own.supervisor_ids or [])
                   for row, own in zip(definition.per_person, chosen, strict=True)]
    references = [Line(field=field, values=values) for row, people in zip(definition.per_person, line_people, strict=True)
                  for field, values in [('person_ids', people), ('category_ids', row.category_ids),
                      ('programme_ids', [row.programme_id] if row.programme_id else []),
                      ('service_ids', row.service_ids), ('assignment_type_ids', row.assignment_type_ids)]]
    condition_reference_rows(db, actor, Line(conditions=references), tags=False, reference_rows=reference_rows)
    for row, people, own in zip(definition.per_person, line_people, chosen, strict=True):
        condition_references(db, actor, own.supervisor_conditions, reference_rows=reference_rows)
        for cls, ids in [(m.Person, people), (m.Category, row.category_ids + (own.trainee_category_ids or [])
                          + (own.overflow_category_ids or [])), (m.Policy, own.required_policy_ids or []), (m.Programme, [row.programme_id] if row.programme_id else []),
                         (m.Service, row.service_ids), (m.AssignmentType, row.assignment_type_ids)]:
            for rid in ids:
                scoped(db, cls, rid, actor, department_people=reference_rows.get(m.Person))
    if definition.calendar_entry_id:
        scoped(db, m.ProgrammeCalendarEntry, definition.calendar_entry_id, actor)
    for policy_id in definition.merged_ids + ([definition.replaces_id] if definition.replaces_id else []):
        scoped(db, m.Policy, policy_id, actor)
    override_checks(db, actor, definition)


MERGED_INTO = "Grouped into "
CHANGED_INTO = "Changed into "


def history_reason(text):
    """A generated history reason as submission validates it again (an Undo): cut to fit, no trailing space."""
    return text[:500].rstrip()
KIND_NAMES = {'restriction': 'time restriction', 'min_rest': 'minimum rest', 'forbidden_transition': 'next-day combination',
              'supervision_limit': 'supervision', 'spread_evenly': 'spread evenly', 'minimum_cover': 'minimum cover', 'maximum_participants': 'maximum people'}


def override_checks(db, actor, definition):
    """A rule may replace another for the people it matches only when that can never weaken safety: both are advisory,
    or the other is a numeric limit and this is the same kind of limit for a strictly narrower group."""
    from packages.domain.conditions import implies
    for target_id in definition.overrides:
        other = scoped(db, m.Policy, target_id, actor)
        theirs = s.PolicyDefinition.model_validate(other.definition, context={'historical': True})
        kind = theirs.rule.kind
        require(other.status != "retired", "OVERRIDE_RETIRED", f"“{other.name}” is retired; choose a rule in use")
        require(not s.safety_rule(other.definition), "OVERRIDE_SAFETY",
                f"“{other.name}” is a {KIND_NAMES.get(kind, kind)} rule. Safety rules can never be replaced by another rule; "
                "propose a change to that rule instead")
        if definition.severity == "advisory" and theirs.severity == "advisory":
            continue
        numeric = numeric_limit(theirs.rule.model_dump())
        require(numeric, "OVERRIDE_NOT_ALLOWED",
                f"“{other.name}” cannot be replaced: only advisory rules (when this rule is advisory too) and numeric limits can be")
        require(definition.rule.kind == kind and (kind != "block_quota" or definition.rule.comparison == "maximum"), "OVERRIDE_KIND",
                f"A limit can only be replaced by the same kind of limit; “{other.name}” is a {kind.replace('_', ' ')} rule")
        require(theirs.severity == "advisory" or definition.severity == "mandatory", "OVERRIDE_SEVERITY",
                f"“{other.name}” is mandatory, so the rule replacing it must be mandatory too")
        mine, their = definition.scope.model_dump(mode="json"), theirs.scope.model_dump(mode="json")
        require(implies(mine, their) and not implies(their, mine), "OVERRIDE_NOT_SPECIFIC",
                f"This rule must be more specific than “{other.name}”: its conditions have to pick out a narrower group "
                "within the people, duties, days and hours that rule covers")


def reads_retired_policies(data):
    """Catalogue bindings and live fact source references can need retired versions; nothing else reads them.
    Without bindings, materialisation skips facts that are not active and on, so their history reads nothing."""
    return bool(data.get('source_bindings') or any(
        fact['data'].get('goal_ref') or (fact['data'].get('line') or {}).get('source_bindings')
        for fact in data.get('scheduling_facts') or ()
        if fact.get('status', 'active') == 'active' and fact.get('on', True)))


def _retired_policy_is_referenced(data, policy):
    """Keep only retired policy rows that live facts or bindings actually name."""
    target = policy.get('id')

    def binding_references(value):
        if not isinstance(value, dict):
            return False
        if value.get('policy_id') == target or value.get('source_policy_id') == target:
            return True
        destinations = value.get('destinations') or ()
        return any(isinstance(destination, dict) and destination.get('id') == target
                   for destination in destinations)

    for raw in data.get('source_bindings') or ():
        if binding_references(raw) or binding_references(raw.get('data') if isinstance(raw, dict) else None):
            return True
    for fact in data.get('scheduling_facts') or ():
        if fact.get('status', 'active') != 'active' or not fact.get('on', True):
            continue
        fact_data = fact.get('data') or {}
        if binding_references(fact_data.get('goal_ref')):
            return True
        line = fact_data.get('line') or {}
        if any(binding_references(pin) for pin in (line.get('source_bindings') or {}).values()):
            return True
    return False


def people_data(db, actor, day, *, last=None, whole=None):
    """What the people side of a rule reads (dated ranks, skills, programmes, rotations, cohorts, clinics they can
    work at) for people in the department on `day`, its retained duty contexts, and that day's local bounds.
    `whole`: a person whose dated records are all read. A rule may count a longer period than the day, and the rota check
    asks what somebody holds at any time in it."""
    from packages.domain.time import local_midnight
    from packages.domain.validation import person_active_on
    from .accounting_calendars import visible_clause as visible_accounting_calendars
    from .date_sets import data as date_set_data
    from .people import period_records
    last = last or day + timedelta(days=1)
    department = db.get(m.Department, actor.department_id)
    organisation = db.get(m.Organisation, department.organisation_id)
    zone = organisation.timezone
    # Dated person records come period-bounded (rotations through the ORM for their mentor); catalogues in one read.
    data = DomainSnapshot({"organisation": {"id": organisation.id, "timezone": zone, "week_start": organisation.week_start}, **period_records(db, department.id, day, last, whole)})
    keyed = {"categories": m.Category, "capabilities": m.Capability, "programmes": m.Programme,
             "rotation_types": m.RotationType, "cohorts": m.Cohort, "types": m.AssignmentType,
             "services": m.Service, "locations": m.Location}
    rows = records_many(db, {
        **{name: (cls, cls.department_id == actor.department_id) for name, cls in keyed.items()},
        "accounting_calendars": (m.AccountingCalendar, visible_accounting_calendars(department.organisation_id, actor.department_id)),
    })
    for name in keyed:
        data[name] = {r["id"]: r for r in rows[name]}
    data["accounting_calendars"] = {r["id"]: r for r in rows["accounting_calendars"]}
    first_membership = {}
    for row in data["memberships"]:
        first = max(day, date.fromisoformat(row["starts_on"]))
        pid = row["person_id"]
        first_membership[pid] = min(first, first_membership.get(pid, first))
    data["people"] = {p.id: record(p) for p in db.scalars(select(m.Person).where(
                          m.Person.organisation_id == department.organisation_id, m.Person.id.in_(first_membership)))
                      if person_active_on(p.active, p.inactive_from, first_membership[p.id])}
    data["tags"] = tag_data(db, [actor.department_id])
    data["date_sets"] = date_set_data(db, [actor.department_id])  # without them no day is inside a line's date set
    from apps.api.snapshots import scheduling_inputs
    data.update(scheduling_inputs(db, [actor.department_id]))
    return with_tags(data), local_midnight(day, zone), local_midnight(last, zone)


def people_now(db, actor, scope, people=None):
    """How many people in the department today match the rule's people side (the same evaluator the checks use)."""

    data, a, b = people or people_data(db, actor, independence.today(db, actor.department_id))
    scope = tag_scope(data, scope)
    return sum(scope_applies(data, scope, pid, None, a, b) for pid in data["people"])


def people_period(db, actor, first, last):
    """Dated membership union, shared by saved and unsaved line previews."""
    require(first < last, 'REACH_PERIOD', 'The end date must be after the start date', 422)
    return people_data(db, actor, first, last=last)


def week_for_person(db, actor, person_id, first, days=7, *, workspace_id=None, context=None, include_trace=False):
    """The lines that hold for a person on each of these days: the answer of rules_for_person for one day after another.
    `lifted`: an approved exception lifts it that day. The people are read once, two days longer for a duty that
    runs into the next."""
    end = first + timedelta(days=days + 2)
    loaded = people_data(db, actor, first, last=end, whole=person_id)[0], end
    answers = [rules_for_person(db, actor, person_id, first + timedelta(days=n), partial=True, loaded=loaded,
                                workspace_id=workspace_id, context=context, include_trace=include_trace)
               for n in range(days)]
    return {'person_id': person_id, 'days': [{'day': answer['day'], 'incomplete': answer['incomplete'], 'lines': [
        {'policy_id': row['policy_id'], 'line_id': (row['own_line'] or {}).get('id'), 'state': 'holds' if row['applies'] else 'replaced',
         **({'lifted': True} if row.get('exception', {}).get('whole') else {})} for row in answer['rules']],
        **({'context': answer['context'], 'trace': answer['trace']} if 'trace' in answer else {})} for answer in answers]}


def sessions_past_midnight(db, actor, day, zone, *, publications=None, recurring_series=None, prefetched_overnight=None):
    """Sessions that begin on this day and run into the next: in published rotas and the drafts this reader may see, and
    recurring sessions, which also know the nights of a rota nobody has made yet."""
    from packages.domain.recurrence import expand_dated, inactive, stored_series_definition
    from packages.domain.time import aware, local_midnight
    from .schedule import LIVE, current_publications, in_force_clause, until
    from ..snapshots import frozen_series_states, shift_records
    a, b = local_midnight(day, zone), local_midnight(day + timedelta(days=1), zone)
    rows = []
    if actor.permits(*s.PERMISSIONS['schedule.read_team']):
        pubs = (current_publications(db, [actor.department_id], day, day + timedelta(days=1), light=True)
                if publications is None else [p for p in publications if p.starts_on < day + timedelta(days=1) and until(p) > day])
        if prefetched_overnight is not None:
            overnight = prefetched_overnight
        else:
            draft_scope = and_(m.Workspace.department_id == actor.department_id, m.Workspace.status.in_(LIVE), m.Workspace.archived_at.is_(None))
            scope = or_(draft_scope, *(in_force_clause(p, zone) for p in pubs)) if pubs else draft_scope
            overnight = list(db.scalars(select(m.Shift).join(m.Workspace, m.Workspace.id == m.Shift.workspace_id).where(
                scope, m.Shift.cancelled.is_(False), m.Shift.start >= a, m.Shift.start < b, m.Shift.end > b)))
        by_pub_ws = {p.workspace_id: p for p in pubs}
        pub_shifts = [sh for sh in overnight if sh.workspace_id in by_pub_ws]
        draft_shifts = [sh for sh in overnight if sh.workspace_id not in by_pub_ws]
        if pub_shifts:
            grouped = {}
            for row in shift_records(db, pub_shifts, include_participants=False):
                grouped.setdefault(row['workspace_id'], []).append(row)
            for wid, items in grouped.items():
                pub = by_pub_ws[wid]
                rows += [{**row, 'publication_id': pub.id} for row in frozen_series_states(items, pub) if not inactive(row)]
        if draft_shifts:
            rows += shift_records(db, draft_shifts, include_participants=False)
    series_iter = recurring_series if recurring_series is not None else db.scalars(select(m.RecurringSeries).where(
        m.RecurringSeries.department_id == actor.department_id, m.RecurringSeries.active.is_(True), m.RecurringSeries.starts_on <= day,
        or_(m.RecurringSeries.ends_on.is_(None), m.RecurringSeries.ends_on > day)))
    for series in series_iter:
        get = series.__getitem__ if isinstance(series, dict) else lambda k: getattr(series, k)
        definition = stored_series_definition(get('definition'))
        rows += [{'id': get('id'), '_quota_subject_context': True, 'assignment_type_id': get('assignment_type_id'),
                  'location_id': get('location_id'), 'service_ids': definition.service_ids, 'start': times['start'], 'end': times['end']}
                 for times in expand_dated(definition, day, day + timedelta(days=1), [])]
    return [row for row in rows if a <= aware(row['start']) < b < aware(row['end'])]


def rules_for_person(db, actor, person_id, day, *, partial=False, loaded=None, workspace_id=None,
                     context=None, include_trace=False, person=None, shared_publications=None,
                     shared_exceptions=None, prefetched=None, prefetched_overnight=None):
    """Which active department rule applies to a person on a day, with the number they get and why: their own line
    of a rule template, the rule's conditions, or another rule that replaces it for them. A line that applies only
    because a duty runs into the next day also has `until`, when that duty ends. All lines share one budget of sessions
    to try. A rule with an approved exception for them on that day still `applies`, with the `exception`, its days, and
    `whole`: it holds the whole period the rule counts that day in, so the check lifts the rule. If not, the number still counts.
    A line that it cannot settle refuses the answer, unless the reader asks for a `partial` one: then `incomplete`
    names the rules with such a line. A reader who does not know that field never takes a part for the whole. `scope`
    says whom and where the deciding line is for, as written.
    `loaded`: (people_data with all of this person, the day it ends before), read once for several days (week_for_person)."""
    from packages.domain.conditions import ScopeContextLimit, active_rules, change_points
    from packages.domain.person_day import holds_on_day, night_duties, night_duty
    from packages.domain.quotas import MAX_SUBJECT_CONTEXTS, counted_periods, period_bounds
    from packages.domain.rule_map import session_side
    from packages.domain.time import aware, local_midnight, week_start_of, zone_info
    from packages.domain.validation import exception_for, index_person_rows, person_active_for_interval, workload_windows
    require_catalogue_read(actor, 'policies')
    person = person if person is not None else scoped(db, m.Person, person_id, actor)
    workspace = scoped(db, m.Workspace, workspace_id, actor) if workspace_id else None
    if workspace is not None:
        require(workspace.starts_on <= day < workspace.ends_on, 'NOT_FOUND', 'Record not found', 404)
    if context:
        # Validate every supplied foreign key through the tenant-scoped lookup.
        for ident, model in ((context.get('service_id'), m.Service),
                             (context.get('location_id'), m.Location),
                             (context.get('assignment_type_id'), m.AssignmentType)):
            if ident:
                scoped(db, model, ident, actor)
        if context.get('time') is not None:
            try:
                clock_time.fromisoformat(context['time'])
            except (TypeError, ValueError):
                require(False, 'VALUE_INVALID', 'time must be HH:MM', 422)
    organisation = db.get(m.Organisation, actor.organisation_id)
    zone = organisation.timezone
    if prefetched is not None:
        rule_rows = prefetched
    else:
        rule_sources = {
            'policies': (m.Policy, m.Policy.department_id == actor.department_id),
            'floors': (m.OrganisationComplianceFloor, and_(m.OrganisationComplianceFloor.organisation_id == actor.organisation_id, m.OrganisationComplianceFloor.status == 'active')),
            'recurring_series': (m.RecurringSeries, and_(m.RecurringSeries.department_id == actor.department_id, m.RecurringSeries.active.is_(True),
                                                         m.RecurringSeries.starts_on <= day, or_(m.RecurringSeries.ends_on.is_(None), m.RecurringSeries.ends_on > day))),
        }
        rule_order = {'floors': (m.OrganisationComplianceFloor.starts_on, m.OrganisationComplianceFloor.id)}
        if shared_exceptions is None:
            rule_sources['exceptions'] = (m.PolicyException, and_(m.PolicyException.department_id == actor.department_id,
                                                                  m.PolicyException.person_id == person.id, m.PolicyException.status == 'approved'))
            rule_order['exceptions'] = (m.PolicyException.starts_on, m.PolicyException.seq)
        rule_rows = records_many(db, rule_sources, order_by=rule_order)
    nights = sessions_past_midnight(db, actor, day, zone, publications=shared_publications,
                                    recurring_series=rule_rows['recurring_series'], prefetched_overnight=prefetched_overnight)
    # The people are read to the end of the longest of those duties.
    last = max([day + timedelta(days=1), *(aware(row['end']).astimezone(zone_info(zone)).date() for row in nights)]) + timedelta(days=1)
    if loaded is not None and last <= loaded[1]:
        data, a = DomainSnapshot(loaded[0]), local_midnight(day, zone)
    else:
        data, a, _ = people_data(db, actor, day, last=last, whole=person.id)
    b = local_midnight(day + timedelta(days=1), zone)
    data["people"] = {**data["people"], person.id: record(person)}
    if not person_active_for_interval(data, person.id, a, b):
        return {"person_id": person.id, "day": day.isoformat(), "rules": [], **({"incomplete": []} if partial else {})}
    from .org_floors import projected_rows as project_org_floors
    policies = list(rule_rows['policies'])
    policies.extend(project_org_floors(rule_rows['floors'], as_of=day))
    data["policies"] = [p for p in policies if not p["definition"].get("workspace_id") or
                         workspace is not None and p["definition"].get("workspace_id") == workspace.id]
    if workspace is not None and workspace.rule_adjustments:
        from packages.domain.rule_map import adjusted_rules
        data["policies"] = [adjusted_rules(p, workspace.rule_adjustments) for p in data["policies"]]
        data["policies"] = [p for p in data["policies"] if p is not None]
    if context:
        # The condition evaluator synthesizes possible sessions. Restrict those
        # sessions to the requested context while retaining its normal hierarchy.
        data['_applies_context'] = {key: value for key, value in context.items() if value is not None}
    data.pop('_catalogue_v2_materialized', None)
    policies = [p for p in with_tags(data, explain=True)["policies"] if p['status'] == 'active']
    data['_asked_days'] = day, day + timedelta(days=1)
    data["policies"] = active_rules(policies, context=data)
    data['_person_rows'] = index_person_rows(data)
    data['_line_index_cache'], data['_person_dates_cache'] = {}, {}
    data['_quota_subject_context_budget'] = [MAX_SUBJECT_CONTEXTS]
    data['exceptions'] = ([e for e in shared_exceptions if e['status'] == 'approved']
                          if shared_exceptions is not None else rule_rows['exceptions'])
    plain = active_rules(policies, overrides=False, context=data)
    names = {p["id"]: p["name"] for p in policies}
    duties, until, answers, incomplete = night_duties(data, nights, day, a, b), {}, {}, []
    def matched(copy):  # None: not known
        key = id(copy)  # the copies live as long as this request
        if key not in answers:
            try:
                answers[key] = holds_on_day(data, copy, person.id, a, b)
                if not answers[key] and (duty := night_duty(data, copy, person.id, duties)) is not None:
                    answers[key], until[key] = True, duty['end'].astimezone(zone_info(zone))
            except ScopeContextLimit:
                if not partial:
                    raise
                answers[key] = None
        return answers[key]
    def unknown(copies):
        return any(answers.get(id(c), False) is None for c in copies)
    def night(copy):
        end = until.get(id(copy))
        return ({}, '') if end is None else ({'until': end.isoformat()}, f'For a duty that runs until {end:%a %H:%M}. ')
    def lifted(copy):
        found = exception_for(data, copy, person.id, a, b)
        if found is None:
            return {}
        # The check lifts a limit only where the exception holds its whole counting period.
        rule, end, lo, hi = copy['definition']['rule'], max(b, until.get(id(copy), b)), a, b
        if rule['kind'] in ('max_hours', 'max_duties'):
            # A duty counts in the period it begins in, its hours in every period they reach.
            reach = end if rule['kind'] == 'max_hours' else b
            if rule['window'] == 'rolling':  # forward from a duty's start and back from its end, by the clock
                days = timedelta(days=rule['window_days'])
                lo, hi = min(a - days, local_midnight(day - days, zone)), max(reach + days, local_midnight(day + timedelta(days=1) + days, zone))
            else:
                periods = workload_windows(a, reach, rule, zone, week_start_of(data))
                lo, hi = min(p[0] for p in periods), max(p[1] for p in periods)
        elif rule['kind'] == 'restriction':
            hi = end
        elif rule['kind'] == 'block_quota' and rule.get('ends_on') and not rule.get('repeat'):
            lo, hi = (local_midnight(date.fromisoformat(str(rule[key])), zone) for key in ('starts_on', 'ends_on'))
        else:
            # Days in a row, a pair of duties, …: how far it reaches depends on the duties.
            lo = hi = None
        whole = lo is not None and exception_for(data, copy, person.id, lo, hi) is not None
        return {'exception': {**{key: found[key] for key in ('id', 'starts_on', 'ends_on')}, 'whole': whole}}
    def beside(copy, mine):
        """Other numbers of the rule that hold on another day of the week or period this day counts in: work on both days counts for each."""
        rule, day_after, found = copy['definition']['rule'], timedelta(days=1), []
        if '_counted_scope' not in copy or rule['kind'] not in ('max_hours', 'max_duties', 'block_quota'):
            return ''  # in a run of days or weekends the last one has the number
        if rule['kind'] == 'block_quota':
            periods = [period_bounds(p, zone) for p in counted_periods(data, copy, person.id, a, b)]
        elif rule['window'] == 'rolling':
            periods = [(local_midnight(day - timedelta(days=rule['window_days'] - 1), zone), local_midnight(day + timedelta(days=rule['window_days']), zone))]
        else:
            periods = workload_windows(a, b, rule, zone, week_start_of(data))
        others = [c for c in mine if c is not copy and '_counted_scope' in c and c['kind'] == copy['kind'] and not matched(c)]
        edges = [local_midnight(date.fromisoformat(str(c[key])), zone) for c in mine for key in ('starts_on', 'ends_on') if c.get(key)]
        for c in others:
            days = {x for lo, hi in periods for x in (lo, *change_points(data, person.id, lo, hi), *(edge for edge in edges if lo < edge < hi))}
            if any(holds_on_day(data, c, person.id, x, local_midnight(x.astimezone(zone_info(zone)).date() + day_after, zone)) for x in sorted(days)):
                line = c.get('template_line')
                found.append(f"line {line['line'] + 1}" if line and line.get('id') else 'another number of theirs' if line else 'the rule’s own number')
        period = 'week' if rule.get('window') == 'week' or rule.get('window_alignment') == 'calendar_week' else 'period'
        counts = ('the one of the last day they work counts all the work, the one before it only its own days' if '_others' in copy
                  else 'if they work on both, each number counts all the work')
        return f". On other days of this {period} {' and '.join(dict.fromkeys(found))} holds: {counts}" if found else ''
    # Populate the complete answer cache before selecting a copy or producing a
    # trace.  A lazy ``next(filter(...))`` leaves later copies unevaluated, which
    # the trace then misreports as not matching instead of preserving unknown,
    # both-apply and outranked semantics.
    if include_trace or context or workspace_id:
        for copy in [*data['policies'], *plain]:
            matched(copy)

    def rota_adjusted(copy, policy):
        return bool(copy.get('rota_adjusted') or workspace and any(row.get('policy_id') == policy['id'] for row in workspace.rule_adjustments))

    def rule_source_surface(copy, policy):
        if policy.get('org_floor'):
            return 'org_floor'
        if rota_adjusted(copy, policy):
            return 'rota_adjustment'
        return 'catalogue'

    result = []
    for policy in sorted(policies, key=lambda p: p["name"].casefold()):
        mine = [c for c in data["policies"] if c["id"] == policy["id"]]
        left = {"policy_id": policy["id"], "name": policy["name"]}
        if policy["definition"]["rule"]["kind"] == "catalogue":
            # Number by number: each copy that holds is one number they get, from the line that sets it (a number their
            # own line leaves blank comes from a broader line, whose copy then holds for them too).
            for c in filter(matched, mine):
                safety = s.safety_rule(c['definition'])
                line, (extra, words) = c["template_line"], night(c)
                result.append({"policy_id": policy["id"], "name": policy["name"], "kind": c["kind"], "severity": c["definition"]["severity"],
                               "applies": True, "rule": c["definition"]["rule"], "scope": line_scope(c), "own_line": line, "overridden_by": [], "overrides": [],
                               "source_surface": rule_source_surface(c, policy),
                               **extra, **lifted(c), "why": words + f"Line {line['line'] + 1} of this rule: its {line['slot'].replace('+', ' and ')}"
                                      + (" (safety: every line that holds applies)" if safety else " (the most specific line that sets it)") + beside(c, mine)})
            if unknown(mine):
                incomplete.append(left)
            continue
        hit = next(filter(matched, mine), None)
        whole = [c for c in plain if c["id"] == policy["id"]] if hit is None else []
        base = hit or next(filter(matched, whole), None)
        others = {o["id"] for o in policies if policy["id"] in (o["definition"].get("overrides") or [])} if hit is None and base else ()
        above = [c for c in data["policies"] if c["id"] in others]
        winners = {c["id"] for c in above if matched(c)}
        if unknown(mine + whole + above):
            incomplete.append(left)
            if hit is None:  # "Replaced" would be a guess
                continue
        if base is None:
            continue
        winners = [o["id"] for o in policies if o["id"] in winners]
        line, (extra, words) = base.get("template_line"), night(base)
        replaced = "Replaced for this person by " + ", ".join(f"“{names[w]}”" for w in winners)
        if any("_counted_scope" in c for c in mine) and any(session_side(o["definition"]) for o in policies if o["id"] in winners):
            replaced += ". In a period or run of days that also has other work, this limit still holds and counts this work"
        why = words + (replaced if hit is None
               else f"Line {line['line'] + 1} of this rule (the most specific line that holds for them)" if line and line.get("id")
               else "Their own number in this rule’s per-person table" if line
               else "Matches this rule’s conditions" + (" (not listed in its per-person table)" if policy["definition"].get("per_person") else ""))
        why += beside(base, mine) if hit is not None else ''
        result.append({"policy_id": policy["id"], "name": policy["name"], "kind": base["kind"], "severity": base["definition"]["severity"],
                       "applies": hit is not None, "rule": base["definition"]["rule"], "scope": line_scope(base), "own_line": line,
                       "source_surface": rule_source_surface(base, policy),
                       "overridden_by": winners if hit is None else [], "overrides": policy["definition"].get("overrides") or [],
                       **extra, **(lifted(base) if hit is not None else {}), "why": why})
    response = {"person_id": person.id, "day": day.isoformat(), "rules": result, **({"incomplete": incomplete} if partial else {})}
    if include_trace or context or workspace_id:
        response['context'] = {'workspace_id': workspace_id, **(context or {})}
        selected = {(row['policy_id'], (row.get('own_line') or {}).get('id')) for row in result}
        trace = []
        for policy in sorted(policies, key=lambda p: p['id']):
            copies = [copy for copy in data['policies'] if copy['id'] == policy['id']]
            source_lines = {line.get('id'): line for line in policy.get('definition', {}).get('rule', {}).get('lines', [])}
            matching = [copy for copy in copies if answers.get(id(copy)) is True]
            winner_ids = {line_id for policy_id, line_id in selected if policy_id == policy['id'] and line_id}
            for copy in sorted(copies, key=lambda item: ((item.get('template_line') or {}).get('line', 0),
                                                          (item.get('template_line') or {}).get('slot', ''),
                                                          item.get('id', ''))):
                line = copy.get('template_line', {}).get('line') if copy.get('template_line') else None
                line_id = (copy.get('template_line') or {}).get('id')
                exception = lifted(copy).get('exception') or {} if answers.get(id(copy)) is True else {}
                answer = answers.get(id(copy))
                if answer is None:
                    status, rejected = 'unknown_context', 'applicability is unresolved with the supplied context'
                elif answer is not True:
                    status, rejected = 'not_matching_context', 'does not match person, date, or supplied context'
                elif rota_adjusted(copy, policy):
                    status, rejected = 'adjusted_by_rota', None
                elif exception:
                    status, rejected = 'lifted_by_exception', None
                elif copy.get('inherited_from_publication_id'):
                    status, rejected = 'inherited', None
                elif line_id in winner_ids or (line_id is None and any(
                        row['policy_id'] == policy['id'] and row.get('applies') for row in result)):
                    status, rejected = ('both_apply' if len(matching) > 1 else 'winning'), None
                else:
                    status, rejected = 'outranked', 'a more specific matching line applies'
                scope = line_scope(copy)
                trace.append({'status': status, 'policy_id': policy['id'], 'line_id': line_id,
                              'rule_name': policy['name'], 'kind': copy.get('kind'),
                              'tier': tier(source_lines.get(line_id) or {}),
                              'scope': scope, 'where_summary': scope.get('where') or scope,
                              'source_surface': 'org_floor' if policy.get('org_floor') else
                                                ('rota_adjustment' if status == 'adjusted_by_rota' else
                                                ('exception' if status == 'lifted_by_exception' else
                                                 ('person_quota' if policy['definition']['rule']['kind'] != 'catalogue' else 'catalogue'))),
                              'outranked_by': sorted(winner_ids) if status == 'outranked' else [],
                              'inherited_from': copy.get('inherited_from_publication_id'),
                              'unresolved': status == 'unknown_context',
                              'matched_predicates': [key for key, value in (context or {}).items() if value is not None and
                                                     key != 'time'], 'rejected_reason': rejected})
        response['trace'] = trace
    return response


def line_scope(copy):
    """Who, where, days and hours as they were written: a tag by its id (read with `with_tags(explain=True)`), and
    without the conditions precedence adds for the checks."""
    from packages.domain.conditions import INTERNAL, read_for
    copy = read_for(copy)[0]
    def kept(node):
        if 'conditions' not in node:
            return None if node.get('field') in INTERNAL else node
        lines = [line for child in node['conditions'] if (line := kept(child)) is not None]
        if len(lines) == 1 < len(node['conditions']) and 'conditions' in lines[0]:
            return lines[0]  # precedence had wrapped the line's own conditions
        return {**node, 'conditions': lines} if lines else None
    scope = copy.get('_authored_scope') or copy['definition'].get('scope') or {}
    return {**scope, 'conditions': kept(scope['conditions'])} if scope.get('conditions') else scope


def policy_reach(db, actor, day, workspace_id=None, starts_on=None, ends_on=None, details=False, policy_id=None, line_id=None, *, people=None):
    """How many people each active or proposed department rule reaches on a day (the evaluator every check uses).

    A saved line given both a first and a last day is counted over them. Any other line is counted on `day`, as the
    Rules list counts it, moved to the nearest day it counts on when it has not begun or has ended. The reply names
    the days it answers for."""
    from packages.domain.rule_map import reach
    require_catalogue_read(actor, 'policies')
    require((starts_on is None) == (ends_on is None), 'REACH_PERIOD', 'Choose both start and end dates', 422)
    if policy_id and line_id and starts_on is None:
        from packages.domain.rule_lines import when
        from .scoring_defaults import seeded_rows
        policy = scoped(db, m.Policy, policy_id, actor)
        rule = seeded_rows(db, [record(policy)])[0]['definition']['rule']
        line = next((line for line in rule.get('lines') or [] if line['id'] == line_id), None)
        require(line is not None, 'NOT_FOUND', 'Rule line not found', 404)
        first, last = when(rule, line)
        first = max(policy.starts_on, date.fromisoformat(str(first)) if first else policy.starts_on)
        ends = [date.fromisoformat(str(last)) if last else None, policy.ends_on]
        if workspace_id:
            workspace = scoped(db, m.Workspace, workspace_id, actor)
            first = max(first, workspace.starts_on)
            ends.append(workspace.ends_on)
        last = min((end for end in ends if end is not None), default=None)
        if workspace_id or line.get('starts_on') and line.get('ends_on'):
            starts_on, ends_on = first, last
        elif day < first or last is not None and day >= last:
            day = first if day < first else last - timedelta(days=1)
            people = None
    details = details or workspace_id is not None or starts_on is not None or line_id is not None
    if details:
        require_role(actor, 'coordinator', 'approver', 'programme_lead', 'auditor')
    if workspace_id:
        workspace = scoped(db, m.Workspace, workspace_id, actor)
        data = domain_snapshot(db, workspace)
        from packages.domain.time import local_midnight
        first, last = starts_on or workspace.starts_on, ends_on or workspace.ends_on
        a, b = (local_midnight(d, data['organisation']['timezone']) for d in (first, last))
        require(workspace.starts_on <= first and last <= workspace.ends_on, 'REACH_PERIOD',
                'Choose a period inside this rota', 422)
        policies = [p for p in data['policies'] if p['department_id'] == actor.department_id and p['status'] in ('active', 'proposed')]
    else:
        data, a, b = people_period(db, actor, starts_on, ends_on) if starts_on else people or people_data(db, actor, day)
        from .scoring_defaults import seeded_rows
        query = select(m.Policy).where(m.Policy.department_id == actor.department_id)
        if not reads_retired_policies(data):
            query = query.where(m.Policy.status.in_(('active', 'proposed')))
        policies = seeded_rows(db, [record(p) for p in db.scalars(query)])
        data['policies'] = [p for p in policies if not p['definition'].get('workspace_id')]
        retained = reads_retired_policies(data)
        policies = [p for p in with_tags(data)['policies']
                    if p['status'] in ('active', 'proposed') or retained and _retired_policy_is_referenced(data, p)]
    require(a < b, 'REACH_PERIOD', 'The end date must be after the start date', 422)
    selected = [p for p in policies if policy_id is None or p['id'] == policy_id]
    validation_selected = selected
    if policy_id is not None and not selected:
        require(workspace_id is not None, 'NOT_FOUND', 'Rule not found', 404)
        from .scoring_defaults import seeded_rows
        validation_selected = seeded_rows(db, [record(scoped(db, m.Policy, policy_id, actor))])
        require(validation_selected[0]['status'] in ('active', 'proposed'), 'NOT_FOUND', 'Rule not found', 404)
        if not workspace_id:
            selected = validation_selected
    elif policy_id is not None:
        from .scoring_defaults import seeded_rows
        validation_selected = selected = seeded_rows(db, selected)
    if line_id is not None:
        require(any(line.get('id') == line_id for p in validation_selected for line in p['definition']['rule'].get('lines') or []),
                'NOT_FOUND', 'Rule line not found', 404)
    effective_policies = policies
    if policy_id is not None:
        # The rules that replace it, and those that replace them, decide whom it still reaches.
        effective_policies, ids = list(selected), {p['id'] for p in selected}
        while more := [p for p in policies if p['id'] not in ids and p['status'] == 'active' and ids & set(p['definition'].get('overrides') or ())]:
            effective_policies += more
            ids |= {p['id'] for p in more}
    if not details:
        return {'reach': reach(data, effective_policies, a, b, policy_id=policy_id)}
    from zoneinfo import ZoneInfo
    zone = ZoneInfo(data['organisation']['timezone'])
    return {**reach(data, effective_policies, a, b, details=True, policy_id=policy_id, line_id=line_id),
            'starts_on': a.astimezone(zone).date().isoformat(), 'ends_on': b.astimezone(zone).date().isoformat(),
            'workspace_id': workspace_id}


def check_policy(db, actor, definition, *, preview=True, stored_quota=False, reach_details=True,
                 lifecycle_candidate=None, replaces_ids=(), activating=False):
    """`reach_details`: False leaves out whom the rule reaches, which only the full reply shows; both refuse the same."""
    require_catalogue_read(actor, 'policies')
    require_role(actor, "coordinator", "admin", "approver")
    issues = _activation_phase(db, 'compile', definition_issues, definition, stored_quota=stored_quota)
    if not issues and isinstance(definition, dict) and definition['rule'].get('id') == 'handover_overlap':
        from packages.domain.handover import pool_issues
        issues.extend(pool_issues(definition['rule']['lines'], tag_data(db, [actor.department_id])))
    result = {"compatible": not issues, "issues": issues, "compiler_version": COMPILER_VERSION, "feasibility": "not_checked"}
    if not issues:
        def validate():
            value = s.PolicyDefinition.model_validate(definition, context={"stored_quota": stored_quota})
            policy_references(db, actor, value)
            dumped = value.model_dump(mode='json')
            candidate = lifecycle_candidate or {
                'id': 'preview', 'revision': 1, 'department_id': actor.department_id,
                'organisation_id': actor.organisation_id, 'status': 'proposed', 'active': True,
                'starts_on': None, 'ends_on': None,
                'definition': dumped,
            }
            candidate = {**candidate, 'definition': dumped, 'organisation_id': actor.organisation_id}
            candidate_workspace_id = dumped.get('workspace_id')
            visible_workspace_ids = set(db.scalars(select(m.Workspace.id).where(
                m.Workspace.department_id == actor.department_id,
                m.Workspace.archived_at.is_(None),
                or_(shared_clause(), m.Workspace.created_by == actor.identity_id))))
            policy_rows = []
            for row in db.scalars(select(m.Policy).where(
                    m.Policy.department_id == actor.department_id,
                    m.Policy.status.in_(('active', 'proposed')))):
                policy = {**record(row), 'organisation_id': actor.organisation_id}
                row_workspace_id = (policy.get('definition') or {}).get('workspace_id')
                if row_workspace_id is not None and (
                        row_workspace_id != candidate_workspace_id or row_workspace_id not in visible_workspace_ids):
                    continue
                policy_rows.append(policy)
            if lifecycle_candidate is None:
                matches = [row for row in policy_rows if row.get('definition') == candidate['definition']]
                if len(matches) == 1:
                    existing = matches[0]
                    candidate = {**candidate, 'id': existing['id'],
                                 'revision': existing.get('revision', 1),
                                 'starts_on': existing.get('starts_on'),
                                 'ends_on': existing.get('ends_on')}
            policy_rows = [row for row in policy_rows if row.get('id') != candidate.get('id')]
            from .org_floors import active_rows as active_floor_rows
            lifecycle_rows = [*policy_rows, *active_floor_rows(db, actor.organisation_id)]
            lifecycle = cross_policy_rule_findings(
                [*lifecycle_rows, candidate], candidate_id=candidate['id'],
                tenant_id=actor.organisation_id, department_id=actor.department_id,
                workspace_id=candidate_workspace_id,
                replaces_ids=tuple(replaces_ids) + tuple(dumped.get('overrides') or ()))
            lifecycle = [finding for finding in lifecycle
                         if candidate['id'] in (finding['predecessor_id'], finding['successor_id'])]
            result['lifecycle_findings'] = lifecycle
            if preview:
                blocking = [finding for finding in lifecycle
                            if finding['category'] in {'duplicate', 'precedence_conflict', 'weakens_mandatory_floor'}]
            else:
                # A weaker copy can coexist with a stricter mandatory rule. Runtime
                # evaluation still binds the strictest applicable floor, so activation
                # must reject only a narrow weakening of a broader predecessor (or an
                # immutable organisation floor). Preview continues to report every
                # lifecycle warning for operators.
                candidate_scope = (dumped.get('scope') or {}) if isinstance(dumped, dict) else {}
                person_copy = bool(candidate_scope.get('person_id') or candidate_scope.get('person_ids'))
                blocking = [finding for finding in lifecycle
                            if finding['category'] == 'weakens_mandatory_floor'
                            and (finding.get('predecessor_org_floor')
                                 or (finding.get('predecessor_strictly_broader')
                                     and (not person_copy or finding.get('explicit_replacement'))))]
            if blocking:
                issues.extend({
                    'code': f"RULE_LIFECYCLE_{finding['category'].upper()}",
                    'message': 'This rule conflicts with an effective predecessor or mandatory floor',
                    **finding,
                } for finding in blocking)
                result['compatible'] = False
            if not preview:
                # Activation needs the admission checks; reach details belong to the operator's preview.
                check_definition_count_budget({'tags': tag_data(db, [actor.department_id])}, dumped)
                return result
            people = people_data(db, actor, independence.today(db, actor.department_id))
            data, a, b = people
            result["people_now"] = people_now(db, actor, value.scope.model_dump(mode="json"), people)
            check_definition_count_budget(data, dumped)
            from packages.domain.rule_map import reach
            preview_record = {'id': candidate['id'], 'department_id': actor.department_id, 'status': 'active', 'active': True,
                              'starts_on': candidate.get('starts_on'), 'ends_on': candidate.get('ends_on'),
                              'definition': dumped}
            data['policies'] = [preview_record]
            # This preview contains only the proposed rule, without other rules' source bindings.
            data['_catalogue_v2_materialized'] = True
            found = reach(data, with_tags(data)['policies'], a, b, details=True, refusals=not reach_details)['details']
            if reach_details:
                result['reach_details'] = found.get(candidate['id'], {'lines': []})
            return result
        result = _activation_phase(db, 'validation', validate)
    return result


def require_policy_version(db, actor, *definitions, retained=(), converted=False):
    """`converted`: the department's active conversion, when already read (False: read it here)."""
    if not definitions:
        return
    if converted is False:
        converted = db.scalar(select(m.CatalogueConversion.id).where(
            m.CatalogueConversion.department_id == actor.department_id, m.CatalogueConversion.status == 'active'))
    if not converted:
        return
    from .catalogue_version import department_version

    def admitted(definition):
        rule = definition['rule']
        if rule['kind'] == 'catalogue' and rule.get('catalogue_version', 1) == 2:
            return True
        if rule['kind'] not in {'balance_goal', 'block_quota'} or definition['severity'] != 'advisory' or definition.get('merged_ids'):
            return False
        # Existing approved defaults and their reviewed successors retain their authenticated provenance on Undo.
        old = next((p for p in retained if p.definition == definition and p.approved_by is not None), None)
        if old is not None:
            candidate = {**record(old), 'status': 'active'}
        elif previous := definition.get('replaces_id'):
            old = scoped(db, m.Policy, previous, actor)
            if not (old.status == 'active' and old.active and old.kind == rule['kind'] == old.definition['rule']['kind']
                    and old.definition['severity'] == 'advisory'):
                return False
            candidate = old
        else:
            return False
        return department_version(db, actor.department_id, [candidate]) == 2

    require(all(admitted(d) for d in definitions), 'USE_CATALOGUE_V2',
            'Propose v2 catalogue lines or person scheduling facts in a converted department', 409)


def create_policy(db, actor, command, catalogue=False, blueprint_provenance=None):
    require_role(actor, "coordinator", "admin")
    value = s.PolicyInput.model_validate(command.payload)
    from apps.api.errors import require_compatible_overtime_lines, require_compatible_supervision
    require_compatible_supervision(command.payload)
    require_compatible_overtime_lines(command.payload)
    inherited_provenance = {}
    if value.definition.replaces_id:
        previous_row = scoped(db, m.Policy, value.definition.replaces_id, actor)
        previous = previous_row.definition
        require_compatible_supervision(previous)
        require(s.QUOTA_PRORATION_WRITES or not s.has_quota_policy(previous['rule']),
                'QUOTA_READ_ONLY', s.QUOTA_PRORATION_READ_ONLY)
        if blueprint_provenance is None:
            previous_adoption = db.scalar(select(m.PolicyBlueprintAdoption).where(
                m.PolicyBlueprintAdoption.department_id == actor.department_id,
                m.PolicyBlueprintAdoption.policy_id == previous_row.id,
            ))
            if previous_adoption is not None:
                inherited_provenance = {
                    'blueprint_id': previous_adoption.blueprint_id,
                    'blueprint_revision': previous_adoption.blueprint_revision,
                    'blueprint_content_hash': previous_adoption.blueprint_content_hash,
                }
    require(not s.duty_relative_dates(value.definition), 'DUTY_RELATIVE_DATE', s.DUTY_RELATIVE_REASON, 422)
    require(value.definition.rule.kind != 'handover_overlap', 'USE_RULE_CATALOGUE',
            'Change handover overlap in Rules', 422)
    require(value.definition.rule.kind != 'team_lead_requirement' and value.definition.legacy_lead_conversion is None,
            'USE_RULE_CATALOGUE', 'Change team leads in Rules', 422)
    require(value.definition.seeded_line_ids is None, 'SOURCE_BINDING_IMMUTABLE',
            'The proposal seed baseline is captured by the server', 409)
    # Catalogue rules are proposed through the catalogue (one waiting version each, its checks): rule.propose.
    require(catalogue or value.definition.rule.kind != "catalogue", "USE_RULE_CATALOGUE", "Propose catalogue rules from the rule catalogue", 422)
    require_policy_version(db, actor, value.definition.model_dump(mode='json'))
    # The writer is held here: only what admits the rule, never the editor's preview of whom it reaches.
    candidate_id = str(uuid.uuid4())
    checked = check_policy(db, actor, value.definition, preview=False, lifecycle_candidate={
        'id': candidate_id, 'revision': 1, 'department_id': actor.department_id,
        'organisation_id': actor.organisation_id, 'status': 'proposed', 'active': True,
        'starts_on': value.starts_on.isoformat(),
        'ends_on': value.ends_on.isoformat() if value.ends_on else None,
        'definition': value.definition.model_dump(mode='json'),
    })
    require(checked['compatible'], "SOLVER_RULE_INCOMPATIBLE",
            "Adjust the highlighted rule settings before saving", 422, checked['issues'])
    values = value.model_dump()
    values["definition"] = stored_definition(json_value(values["definition"]))
    if catalogue:
        from .scoring_defaults import seed_line_ids
        sources = value.definition.merged_ids + ([value.definition.replaces_id] if value.definition.replaces_id else [])
        values['definition']['seeded_line_ids'] = sorted(seed_line_ids(db, sources))
    provenance = blueprint_provenance if blueprint_provenance is not None else inherited_provenance
    row = m.Policy(id=candidate_id, department_id=actor.department_id, kind=value.definition.rule.kind,
                    status="proposed", created_by=actor.identity_id, **values)
    db.add(row)
    db.flush()
    if provenance:
        db.add(m.PolicyBlueprintAdoption(
            organisation_id=actor.organisation_id,
            department_id=actor.department_id,
            policy_id=row.id,
            blueprint_id=provenance['blueprint_id'],
            blueprint_revision=provenance['blueprint_revision'],
            blueprint_content_hash=provenance['blueprint_content_hash'],
        ))
        db.flush()
    history(db, actor, "policy", row, value.source)
    from .common import outbox
    outbox(db, actor, f"rule:{row.id}:{row.revision}", "rule", {"policy_id": row.id})
    return {"record": {**record(row), **provenance} if provenance else record(row),
            "lifecycle_findings": checked.get('lifecycle_findings', []),
            "message": "Proposed policy saved; it is not active until independently approved."}


def policy_impact(db, actor, policy, *, details=True, acknowledge_unresolved=False, workspaces=None, retired_ids=(),
                  active=None, compare=False):
    """`active`: whether the rules apply to rotas in force (a retired rule's restore: as approved before its retirement).
    `compare`: each rota's findings before and after the change, compared (a restore that retires versions again can
    clear their findings while the rule itself, inactive or switched off, adds none): `findings` are those it adds,
    whatever rule they are from, and `cleared` those it removes."""
    require_role(actor, "coordinator", "admin", "approver")
    policies = policy if isinstance(policy, list) else [policy]
    policy_ids = {p.id for p in policies}
    policy_ids.update(pin['policy_id'] for p in policies for line in p.definition['rule'].get('lines') or []
                      for pin in (line.get('source_bindings') or {}).values())
    impact = []
    # Only rotas still being planned and overlapping the rules' dates: published rotas keep the rules they were approved under.
    from .rule_effects import affected_workspaces
    if workspaces is None:
        workspaces = affected_workspaces(db, actor, policies)
    require(len(workspaces) <= 100, "IMPACT_LIMIT", "Impact preview exceeds the bounded interactive workload; operator review required")
    candidates = [{**record(p), "status": "active", **({"active": active} if active is not None else {})} for p in policies]
    if retired_ids:
        retired = {p.id: {**record(p), 'status': 'retired', 'active': False}
                   for p in db.scalars(select(m.Policy).where(m.Policy.department_id == actor.department_id,
                                                            m.Policy.id.in_(set(retired_ids))))}
        candidates = [*retired.values(), *candidates]
    from apps.api.snapshots import activation_shared_inputs
    shared = (activation_shared_inputs(db, db.get(m.Organisation, actor.organisation_id))
              if workspaces else None)
    from .planning import complete_check
    quota_only = not details and all(p.definition['rule']['kind'] == 'block_quota' for p in policies)
    receipt_fast_path = (not details and not retired_ids and len(policies) == 1 and
                         not policies[0].definition.get('replaces_id') and
                         not policies[0].definition.get('merged_ids'))
    receipts = db.info.get('_activation_receipts', {}) if receipt_fast_path else {}
    for workspace in workspaces:
        data = result = None
        try:
            receipt = receipts.get(workspace.id)
            proposed = (receipt or {}).get('checks', {}).get('proposed', {}) if receipt else {}
            validation = proposed.get('validation') if isinstance(proposed, dict) else None
            quota_complete = (not quota_only or
                              (validation or {}).get('quota_report', {}).get('complete', True) is True)
            if (isinstance(validation, dict) and isinstance(validation.get('findings'), list)
                    and quota_complete):
                findings = [finding for finding in validation['findings'] if finding.get('rule_id') in policy_ids]
                if findings:
                    impact.append({'workspace_id': workspace.id, 'workspace_name': workspace.name,
                                   'status': workspace.status, 'findings': findings,
                                   'evaluation': {key: validation[key] for key in CHECK_SUMMARY if key in validation}})
                continue
            # Scope intervals are keyed by clocks and person, but retaining a
            # department-wide cache across rotas makes a long activation grow
            # with every workspace.  Rebuild this bounded per-rota cache; the
            # shared source projection still avoids reloading department rows.
            # A restore's comparison keeps the rota's saved adjustments of the rule (switched off, another number): the
            # restored version is the one they were made for, so they apply again as the restore leaves it.
            data = domain_snapshot(db, workspace, operational=workspace.status == "published", policy_overrides=candidates,
                                   shared_inputs=shared, scope_interval_cache={}, include_fairness=not quota_only,
                                   **({"keep_override_adjustments": True} if compare else {}))
            # Matching facts stay immutable for this check; never share its answers across rotas or commands.
            if (details and not compare and _checked_without(workspace.validation, policy_ids)
                    and complete_check(workspace.validation, data, data['department'].get('generation_defaults'))):
                continue  # The rota's own check read these exact inputs and found nothing under these rules.
            data.update(_policy_applies_cache={}, _policy_applies_people=True, _workload_matches_cache={}, _skip_rounds=True)
            result = evaluate(data, quota_only=True) if quota_only else evaluate(data)
            from packages.domain.conditions import active_rules
            if any(p['id'] in policy_ids and p['kind'] == 'block_quota' for p in active_rules(data)) and result.get("quota_report") is not None:
                require(result["quota_report"]["complete"] or acknowledge_unresolved, "QUOTA_IMPACT_UNRESOLVED",
                        "The complete quota impact could not be evaluated; narrow or reconcile the source before activation",
                        409, {"workspace_id": workspace.id,
                              "findings": [f for f in result["findings"] if f["code"].startswith("QUOTA_")]})
            findings, cleared = [f for f in result["findings"] if f["rule_id"] in policy_ids], []
            if compare:
                findings, cleared = _compared_findings(db, workspace, shared, result)
            if findings or cleared:
                summary = ({'scope': 'quotas', 'quota_complete': result['quota_report']['complete']} if quota_only
                           else {key: result[key] for key in CHECK_SUMMARY if key in result})
                impact.append({"workspace_id": workspace.id, "workspace_name": workspace.name,
                               "status": workspace.status, "findings": findings,
                               **({"cleared": cleared} if compare else {}),
                               "evaluation": result if details else summary})
        finally:
            # Keep only the bounded impact rows. Evaluator caches and their
            # source snapshot must not survive into the next rota.
            if result is not None and not details:
                result.clear()
                del result
            if data is not None:
                data.clear()
                del data
    del shared
    return impact


def _checked_without(check, rule_ids):
    """Whether a saved check has no finding of these rules, in its rows or in what they group."""
    return isinstance(check, dict) and isinstance(check.get('findings'), list) and not any(
        row.get('rule_id') in rule_ids for row in chain(check['findings'], finding_observations(check)))


def _compared_findings(db, workspace, shared, after):
    """The findings `after` (a rota's check with the change) adds and those it clears, against the rota's check as its
    rules are now (by finding substance, packages/domain/finding_identity.py)."""
    from packages.domain.finding_identity import finding_index
    data = domain_snapshot(db, workspace, operational=workspace.status == "published", shared_inputs=shared,
                           scope_interval_cache={})
    try:
        data.update(_policy_applies_cache={}, _policy_applies_people=True, _workload_matches_cache={})
        before, now = finding_index(evaluate(data)), finding_index(after)
    finally:
        data.clear()
    return ([f for key, f in now.items() if key not in before], [f for key, f in before.items() if key not in now])


RULE_CHECK_REQUIRED_MESSAGE = 'Run a fresh check of these rules for this rota before activation'


def context_check_blocker(result):
    if result.get('newly_introduced_contradiction'):
        return 'RULE_INTRODUCES_CONFLICT'
    status = result.get('checks', {}).get('proposed', {}).get('status')
    if status not in {'candidate_feasible', 'requirements_conflict', 'unknown_time_limit'} and not unchanged_input_issues(result.get('checks', {})):
        return 'RULE_CHECK_FAILED'
    return None


def require_context_receipts(db, actor, pending, decisions, *, source_records=None, checked_records=None,
                             compare_problems=False):
    context = (db.info.get('bulk') or {}).get('approval_context')
    if context:
        # Bulk verified the exact union before dispatch; each handler still checks its own unchanged candidate.
        bindings = context['bindings']
        require(context['comparison_checked' if compare_problems else 'feasibility_checked'] and all(p.id in bindings
            and bindings[p.id]['source_hash'] == snapshot_hash(source_records[p.id] if source_records is not None else record(p))
            and bindings[p.id]['checked_hash'] == snapshot_hash(checked_records[p.id] if checked_records is not None else {**record(p), 'status': 'active'})
            for p, _ in pending), 'RULE_CHECK_REQUIRED', RULE_CHECK_REQUIRED_MESSAGE, 409)
        return context['evidence']
    policies = [p for p, _ in pending]
    from .rule_effects import (CHECK_RECEIPT, affected_workspaces, check_result, checked_comparison, effects_allow_decision,
                               disputed_receipts, inconsistent_check, no_new_problems, receipt_current, touches_safety_rules)
    source_hashes = {p.id: snapshot_hash(source_records[p.id] if source_records is not None else record(p)) for p in policies}
    checked_hashes = {p.id: snapshot_hash(checked_records[p.id] if checked_records is not None else {**record(p), 'status': 'active'})
                      for p in policies}
    from apps.api.workspace_baselines import safety_selector_currencies
    safety_selectors = safety_selector_currencies(db, actor, {
        p.id: (checked_records[p.id].get('definition', p.definition) if checked_records is not None else p.definition) or {}
        for p in policies})
    jobs = [scoped(db, m.Job, ident, actor, options=CHECK_RECEIPT) for ident in {i for d in decisions for i in d.check_job_ids}]
    from apps.api.snapshots import FEASIBILITY_RECEIPT_MANIFEST
    receipt_rows = db.execute(select(m.Job.id, m.Job.seq, *FEASIBILITY_RECEIPT_MANIFEST)
                              .where(m.Job.id.in_([job.id for job in jobs]))).all() if jobs else []
    positions = {ident: seq for ident, seq, *_ in receipt_rows}
    receipt_manifests = {ident: tuple(values) for ident, _, *values in receipt_rows}
    workspaces = affected_workspaces(db, actor, policies)
    require(len(workspaces) <= 100, 'IMPACT_LIMIT', 'Too many current rotas for an interactive review')
    evidence = []
    receipt_results = {}
    line_review = all(p.kind == 'catalogue' for p in policies)
    acknowledged = line_review and all(d.acknowledge_unresolved and d.reason and d.reason.strip() for d in decisions)
    review_effects = None
    safety_check_required = compare_problems and bool(workspaces) and touches_safety_rules(
        db, actor, policies, replaces_ids={ident for d in decisions for ident in d.replaces_ids})
    # A feasibility receipt already stores the compact currency hint and the
    # fingerprint it was built from. Prove unchanged inputs from those fields
    # before considering a full snapshot. This is the activation memory guard:
    # normal receipts do not need to materialise every rota and its history.
    candidate_jobs = {workspace.id: [job for job in jobs if job.workspace_id == workspace.id
                                     and job.kind == 'feasibility' and job.status == 'succeeded' and check_result(job)]
                      for workspace in workspaces}
    from apps.api.snapshots import activation_shared_inputs, currency_hint, receipt_currencies
    def build_currencies(db, rows):
        org = db.get(m.Organisation, actor.organisation_id)
        return _activation_phase(db, 'feasibility_fingerprints', feasibility_fingerprints,
            db, rows, shared_inputs=activation_shared_inputs(db, org))
    hints = {workspace.id: currency_hint(db, workspace) for workspace in workspaces}
    feasibility_currencies = receipt_currencies(db, workspaces, candidate_jobs, build_currencies,
                                                feasibility_manifests=receipt_manifests, hints=hints)
    disputes = disputed_receipts(db, (job for group in candidate_jobs.values() for job in group), hints)
    for workspace in workspaces:
        if not any(p.starts_on < workspace.ends_on and (p.ends_on is None or p.ends_on > workspace.starts_on)
                   and p.definition.get("workspace_id") in (None, workspace.id) for p in policies):
            continue
        candidates = candidate_jobs[workspace.id]
        valid = []
        for job in candidates:
            result = check_result(job)
            require(not inconsistent_check(result) and job.id not in disputes, 'RULE_INTRODUCES_CONFLICT',
                    'Resolve conflicting check evidence before deciding', 409,
                    {'workspace_id': workspace.id, 'check_job_id': job.id})
            current = receipt_current(job, result, feasibility_currencies.get(workspace.id), source_hashes,
                                      checked_hashes, safety_selectors=safety_selectors)
            if current:
                valid.append(job)
        # Missing receipts are explicit unresolved evidence, never a successful or feasible check.
        if not valid and acknowledged and len(policies) == 1:
            require(not safety_check_required, 'RULE_CHECK_UNRESOLVED',
                    'Safety rules require a complete effect check; uncertainty cannot be acknowledged', 409)
            from .rule_effects import review
            if review_effects is None:
                review_effects = review(db, actor, policies[0].id)['effect']
            require(effects_allow_decision(review_effects),
                    'RULE_CHECK_UNRESOLVED', 'Wait for running checks and resolve proven conflicts before deciding', 409)
            effects = [e for e in review_effects if e['workspace_id'] == workspace.id]
            require(not any(e.get('repair_evidence') for e in effects), 'RULE_CHECK_REQUIRED',
                    RULE_CHECK_REQUIRED_MESSAGE, 409, {'workspace_id': workspace.id})
            evidence.append({'workspace_id': workspace.id, 'revision': workspace.revision,
                'check_job_id': effects[0]['job_id'] if len(effects) == 1 else None,
                'comparison_complete': False, 'no_new_problems': False,
                'effect': {'status': effects[0]['status'] if len(effects) == 1 else 'unresolved'},
                'review_effects': effects, 'acknowledged_unresolved': True,
                'summary': 'Effect not established; approver accepted the uncertainty with a recorded reason.'})
            continue
        require(valid, 'RULE_CHECK_REQUIRED', RULE_CHECK_REQUIRED_MESSAGE,
                409, {'workspace_id': workspace.id, 'workspace_name': workspace.name})
        job = max(valid, key=lambda j: (j.created_at, positions[j.id]))
        result = check_result(job)
        # policy_impact can reuse this compact proposed validation for the
        # exact receipt/input pair instead of evaluating the same rota again.
        receipt_results[workspace.id] = result
        blocker = context_check_blocker(result)
        require(blocker != 'RULE_INTRODUCES_CONFLICT', 'RULE_INTRODUCES_CONFLICT',
                'This change makes a previously feasible rota impossible; adjust the rule before activation',
                409, {'workspace_id': workspace.id})
        proposed_status = result.get('checks', {}).get('proposed', {}).get('status')
        require(blocker != 'RULE_CHECK_FAILED',
                'RULE_CHECK_FAILED', 'Resolve the configuration or check failure before activation', 409)
        complete, effect, repair = checked_comparison(result)
        if compare_problems and repair:
            replacements = {ident for p in policies for ident in [*(p.definition.get('merged_ids') or ()),
                                                                 p.definition.get('replaces_id')]}
            entries = {p.definition['calendar_entry_id'] for p in policies if p.definition.get('calendar_entry_id')}
            unchecked_calendar_retirement = entries and any(
                p.id not in replacements and p.definition.get('calendar_entry_id') in entries
                for p in policies_with_status(db, actor, 'active'))
            require(not unchecked_calendar_retirement
                    and all(set(d.replaces_ids) <= replacements for d in decisions),
                    'RULE_CHECK_REQUIRED', RULE_CHECK_REQUIRED_MESSAGE, 409, {'workspace_id': workspace.id})
        require(complete or not safety_check_required, 'RULE_CHECK_UNRESOLVED',
                'Safety rules require a complete effect check; uncertainty cannot be acknowledged',
                409, {'workspace_id': workspace.id, 'check_job_id': job.id})
        no_new = complete and no_new_problems(result)
        resolved = no_new if compare_problems else result.get('full_feasibility_established')
        findings = result.get('new_or_worse_findings') or []
        observed = list(finding_observations({'findings': findings}))
        advisory = (complete and proposed_status == 'candidate_feasible'
            and result.get('checks', {}).get('baseline', {}).get('status') == 'candidate_feasible'
            and bool(observed) and all(f.get('severity') == 'warning'
                and (f.get('detail') or {}).get('rule_severity') == 'advisory'
                and not f.get('implementation_error') and f.get('proven') is not False
                and all(r.get('kind') == 'policy' and (r.get('definition') or {}).get('severity') == 'advisory'
                        for r in f.get('requirements', [])) for f in observed))
        references = [{k: f[k] for k in ('code', 'key', 'rule_id', 'shift_id', 'person_id', 'severity') if k in f}
                      for f in observed]
        unresolved = {'workspace_id': workspace.id, 'check_job_id': job.id, 'findings': references,
                      **({'severity': 'advisory'} if advisory else {})}
        known_effect = effect['status'] == 'ready'
        if line_review:
            require(acknowledged or (known_effect and resolved), 'RULE_CHECK_UNRESOLVED',
                    'Acknowledge the added or worsened rota problems before approving this line' if known_effect else
                    'Wait for a complete effect check before approving this line', 409, unresolved)
        else:
            require(resolved or all(d.acknowledge_unresolved for d in decisions), 'RULE_CHECK_UNRESOLVED',
                    'Review and acknowledge the unresolved rota findings before activation', 409, unresolved)
        if compare_problems:
            count = result.get('unchanged_existing_count', 0)
            added = len(result.get('new_or_worse_findings', []))
            evidence.append({'workspace_id': workspace.id, 'check_job_id': job.id,
                **({'effect': effect} if known_effect else {}),
                **({'effect': effect, 'acknowledged_unresolved': True}
                   if line_review and not known_effect and acknowledged else {}),
                'no_new_problems': no_new, 'comparison_complete': complete,
                'unchanged_existing_count': count, 'new_or_worse_count': added,
                **({'repair_evidence': repair} if repair else {}),
                **({'unresolved_findings': references, 'severity': 'advisory'} if not resolved and advisory else {}),
                'summary': effect.get('summary', 'Effect not established') if line_review or repair else f'no new problems; {count} existing unchanged' if no_new else
                           f'adds {added} problems' if added and complete else 'comparison unresolved'})
        else:
            evidence.append({'workspace_id': workspace.id, 'check_job_id': job.id,
                             'full_feasibility_established': bool(result.get('full_feasibility_established'))})
    db.info['_activation_receipts'] = receipt_results
    return evidence


def _activation_commands(command):
    """Expand the public single/batch command into one canonical activation list."""
    if command.kind != "policy.activate_many":
        return [command]
    value = s.PolicyManyActivation.model_validate(command.payload)
    shared = value.model_dump(exclude={"items", "replaces_ids"})
    return [s.Command(kind="policy.activate", target_id=item.policy_id, expected_revision=item.expected_revision,
                      payload={**shared, "replaces_ids": value.replaces_ids if index == 0 else []})
            for index, item in enumerate(value.items)]


def _require_catalogue_predecessors(db, actor, pending, decisions):
    """Check the entire batch against one active set, again inside the serialized writer."""
    from .catalogue_version import catalogue_state
    from .rule_family import require_as_proposed
    from packages.domain.rule_family import family_of
    from apps.api.errors import require_compatible_supervision

    activating = {policy.id for policy, _ in pending}
    proposals = [(policy, decision) for (policy, _), decision in zip(pending, decisions, strict=True)
                 if policy.kind == 'catalogue']
    if not proposals:
        return
    active = policies_with_status(db, actor, 'active')
    native = catalogue_state(db, actor.department_id, active).native
    by_entry = {}
    for policy in active:
        if policy.kind == 'catalogue':
            by_entry.setdefault(policy.definition['rule']['id'], {})[policy.id] = policy
    seen = set()
    message = 'The original rule changed. Reload and propose the change again'
    for proposal, decision in proposals:
        definition = proposal.definition
        require_compatible_supervision(definition)
        rule = definition['rule']
        entry, version = rule['id'], rule.get('catalogue_version', 1)
        require(entry not in seen, 'STALE_REVISION', message, 409)
        seen.add(entry)
        current = by_entry.get(entry, {})
        merged = set(definition.get('merged_ids') or ())
        # The proposal names every rule it retires, and that list is what a later retirement brings back: an approver adds
        # none, and takes none of a grouping's out of it. Version 1 also accepts its only version before, repeated.
        require(set(decision.replaces_ids) <= (merged if version == 1 and merged <= current.keys() else set()),
                'REPLACEMENT_KIND', 'Review other rule retirements separately', 409)
        if entry == 'team_leads':
            continue  # Its reviewed leadership conversion owns the source list.
        if predecessor := definition.get('replaces_id'):
            merged.add(predecessor)
        # A consolidation says itself which of its rules changed, before the checks every other proposal goes through.
        consolidates = bool(merged - current.keys()) and require_as_proposed(db, actor, proposal, activating)
        if version == 2:
            # Older rules approved meanwhile change nothing for this rule: each rule is checked and solved by its own
            # version, and the other order of approvals gives the same rules. Only this entry's own original, or a rule
            # it takes over, can go stale.
            # Rota-only and older rules of the same family may retire with the version before (rule.propose
            # `consolidates`), each still in force; another catalogue rule never does.
            sources = [scoped(db, m.Policy, ident, actor) for ident in sorted(merged - current.keys())]
            require(current.keys() <= merged and len(current) <= 1 and (consolidates or not sources) and all(
                row.definition['rule'].get('catalogue_version') == 2 for row in current.values())
                and all(row.status == 'active' and row.kind != 'catalogue' and family_of(record(row), version) == entry
                        for row in sources), 'STALE_REVISION', message, 409)
        else:
            # A legacy grouping can also retire primitives. Only authenticated
            # seeded defaults can cross versions during an ordinary legacy edit.
            require(entry not in native and current.keys() <= merged and len(current) <= 1,
                    'STALE_REVISION', message, 409)
            require(all((old := scoped(db, m.Policy, ident, actor)).status == 'active'
                        and (old.kind != 'catalogue' or ident in current) for ident in merged),
                    'STALE_REVISION', message, 409)


def _activation_inputs(db, actor, commands):
    """Read and validate activation candidates without changing lifecycle state."""
    pending, decisions = [], []
    require_role(actor, "approver")
    require(0 < len(commands) <= 1000, "POLICY_BATCH_LIMIT", "Select between 1 and 1000 policies")
    require(len({c.target_id for c in commands}) == len(commands), "DUPLICATE_POLICY", "Select each policy once")
    for command in commands:
        require(command.kind == "policy.activate", "WORKFLOW_STATE", "Only policy activation can be batched")
        value = s.PolicyActivationDecision.model_validate(command.payload)
        decisions.append(value)
        policy = scoped(db, m.Policy, command.target_id, actor)
        expected(policy, command.expected_revision)
        require(policy.status == "proposed", "WORKFLOW_STATE", "Only a proposed policy can be activated", 409)
        require(not s.duty_relative_dates(policy.definition), 'DUTY_RELATIVE_DATE', s.DUTY_RELATIVE_REASON, 422)
        if previous := policy.definition.get("replaces_id"):
            old = scoped(db, m.Policy, previous, actor)
            require(old.status == "active", "WORKFLOW_STATE", "Only an active rule can be replaced", 409)
            require(old.kind == policy.kind, "REPLACEMENT_KIND",
                    "A rule can only replace active rules of the same type", 422)
        if policy.kind == 'catalogue':
            from .scoring_defaults import seed_line_ids
            source_ids = [*(policy.definition.get('merged_ids') or []), *value.replaces_ids]
            if policy.definition.get('replaces_id'):
                source_ids.append(policy.definition['replaces_id'])
            sources = set(db.scalars(select(m.Policy.id).where(
                m.Policy.department_id == actor.department_id, m.Policy.id.in_(source_ids))))
            require(set(value.replaces_ids) <= sources, 'NOT_FOUND', 'Record not found', 404)
            # A rule whose rota was made private since is not this approver's to read, so it is never named.
            hidden = sorted(set(source_ids) - sources)
            require(not hidden, 'STALE_REVISION', 'A rule this version replaces is no longer shared. Decline this proposal '
                    'and combine the rules again', 409, {'policy_ids': hidden})
            rule_numbers.require_number(db, actor, policy, sources)
            require(seed_line_ids(db, sources) <= set(policy.definition.get('seeded_line_ids') or []),
                    'STALE_REVISION', 'This rule changed since it was proposed; reload and propose it again', 409)
        checked = check_policy(db, actor, policy.definition, preview=False, lifecycle_candidate=record(policy),
                               replaces_ids=value.replaces_ids, activating=True)
        require(checked['compatible'], "SOLVER_RULE_INCOMPATIBLE",
                "Adjust the rule settings before activation", 422, checked['issues'])
        pending.append((policy, value.reason))
    _require_catalogue_predecessors(db, actor, pending, decisions)
    require_policy_version(db, actor, *(policy.definition for policy, _ in pending),
                           retained=[policy for policy, _ in pending])
    entries, predecessors = set(), set()
    for (policy, _), value in zip(pending, decisions):
        entry = policy.definition.get('calendar_entry_id')
        replaces = set(value.replaces_ids) | set(policy.definition.get('merged_ids') or [])
        if previous := policy.definition.get('replaces_id'):
            replaces.add(previous)
        require(not (entry and entry in entries) and not predecessors.intersection(replaces),
                "WORKFLOW_STATE", "Activate successive versions as separate changes", 409)
        if entry:
            entries.add(entry)
        predecessors.update(replaces)
    return pending, decisions


def _require_independent_safety_change(weakens):
    require(not weakens, 'SELF_APPROVAL',
            'Another authorised person must approve a change that weakens a safety rule', 403)


def _own_retired_safety_rules(db, actor, creator_id, day):
    """Read explicit retirements only, including legacy retirements recorded in the audit log."""
    if not creator_id:
        return []
    identity = db.get(m.Identity, creator_id)
    identities = {creator_id}
    if identity and identity.person_id:
        identities.update(db.scalars(select(m.Identity.id).where(m.Identity.person_id == identity.person_id)))
    P, H, A = m.Policy, m.DefinitionHistory, m.AuditEvent
    earlier = aliased(H)
    legacy = select(A.id).where(A.department_id == actor.department_id, A.target_id == P.id,
        A.action == 'policy.retire', A.actor_id == H.actor_id, A.created_at >= earlier.created_at,
        earlier.snapshot['active'].as_boolean().is_(True)).correlate(P, H, earlier).exists()
    retired = {}
    for old, transition, had_retirement in db.execute(select(P, H, legacy)
            .join(H, (H.object_id == P.id) & (H.object_revision == P.revision) & (H.kind == 'policy'))
            .outerjoin(earlier, (earlier.object_id == P.id) & (earlier.object_revision == P.revision - 1)
                       & (earlier.kind == 'policy') & (earlier.department_id == P.department_id))
            .where(P.department_id == actor.department_id, P.status == 'retired',
                   or_(P.ends_on.is_(None), P.ends_on > day), H.department_id == actor.department_id)):
        if old.status != 'retired' or old.revision != transition.object_revision:
            continue
        explicit = had_retirement and not transition.reason.startswith((MERGED_INTO, CHANGED_INTO, 'Replaced by '))
        signers = transition.snapshot.get('retirement_approvers', [transition.actor_id] if explicit else [])
        if identities.intersection(signers) and s.safety_rule(old.definition):
            retired[old.id] = {**record(old), 'status': 'active', 'active': True}
    for kind, old, _, version in db.info.get('bulk', {}).get('history', ()):
        if (kind == 'policy' and old.department_id == actor.department_id and old.status == 'retired'
                and version['revision'] == old.revision and identities.intersection(version.get('retirement_approvers', ()))):
            retired[old.id] = {**record(old), 'status': 'active', 'active': True}
    return list(retired.values())

def activation_weakens_safety(db, actor, policy, replaces_ids=(), *, predecessors=None):
    from .rule_effects import predecessor_rows
    from .scoring_defaults import seeded_rows

    before = (predecessor_rows(db, actor, [policy], replaces_ids=replaces_ids)
              if predecessors is None else list(predecessors))
    replaced = {old.id for old in before}
    require(set(replaces_ids) <= replaced, 'NOT_FOUND', 'Record not found', 404)
    if entry := policy.definition.get('calendar_entry_id'):
        before.extend(old for old in policies_with_status(db, actor, 'active')
                      if old.id not in replaced and old.definition.get('calendar_entry_id') == entry)
    before = [record(old) for old in before if old.status == 'active']
    if policy.kind == 'catalogue':
        from .rule_family import as_department_rules
        before = as_department_rules(db, actor, before)
    after = [{**record(policy), 'status': 'active'}]
    if before and weakens_safety_rules(seeded_rows(db, before), after):
        return True
    if not s.safety_rule(policy.definition):
        return False
    day = independence.today(db, actor.department_id)
    retired = _own_retired_safety_rules(db, actor, policy.created_by, day)
    return bool(retired) and weakens_safety_rules(seeded_rows(db, retired), after,
        matching_scopes_only=True, from_day=day.isoformat())


def deferred_activation_retirements(db, actor, policy, replaces_ids, *, predecessors=None):
    """An extra older rule stays in force when the proposal does not preserve its protection."""
    selected = set(replaces_ids).difference(policy.definition.get('merged_ids') or (),
                                            [policy.definition.get('replaces_id')])
    if not selected:
        return set()
    from .rule_effects import predecessor_rows
    from .scoring_defaults import seeded_rows

    rows = (predecessor_rows(db, actor, [policy], replaces_ids=selected)
            if predecessors is None else predecessors)
    entry = policy.definition.get('calendar_entry_id')
    candidates = [record(old) for old in rows if old.id in selected and old.status == 'active'
                  and old.definition['rule']['kind'] == policy.definition['rule']['kind']
                  and (not entry or old.definition.get('calendar_entry_id') != entry)
                  and s.safety_rule(old.definition)]
    after = [{**record(policy), 'status': 'active'}]
    return {old['id'] for old in seeded_rows(db, candidates) if weakens_safety_rules([old], after)}


def independent_policy_approver(db, actor, policy):
    return person_key(db, policy.created_by) != person_key(db, actor.identity_id)


def _activation_independence(db, actor, policy, value, *, repair=False):
    independent = independent_policy_approver(db, actor, policy)
    if not independent and not repair:
        _require_independent_safety_change(activation_weakens_safety(db, actor, policy, value.replaces_ids))
    independence.ensure(db, actor, 'rule.activate', independent,
                        'Another authorised person must approve this policy', value.reason, policy.id,
                        allow_self_approval=not repair)


def _activation_stamp(db, actor):
    """Compact relational revisions, including new drafts and check receipts, bind the read to the write."""
    W, P, J = m.Workspace, m.Policy, m.Job
    org = db.get(m.Organisation, actor.organisation_id)
    return snapshot_hash(json_value({
        'actor': (actor.identity_id, actor.department_id),
        'inputs': (org.input_revision, org.availability_revision),
        'department': record(db.get(m.Department, actor.department_id)),
        'policies': [tuple(row) for row in db.execute(select(P.id, P.revision, P.status, P.active).where(
            P.department_id == actor.department_id).order_by(P.id))],
        'workspaces': [tuple(row) for row in db.execute(select(W.id, W.revision, W.content_revision,
            W.status, W.archived_at).join(m.Department).where(
            m.Department.organisation_id == actor.organisation_id).order_by(W.id))],
        'checks': [tuple(row) for row in db.execute(select(J.id, J.revision, J.status).where(
            J.department_id == actor.department_id, J.kind == 'feasibility').order_by(J.id))],
    }))


def prepare_activation(db, actor, command):
    """Compute activation evidence before the serialized writer takes the global lock."""
    db.info['_activation_read'] = True
    db.info['_activation_timing'] = True
    activation_phase_timings(db)
    stamp = _activation_stamp(db, actor)
    commands = _activation_commands(command)
    pending, decisions = _activation_inputs(db, actor, commands)
    deferred = {policy.id: deferred_activation_retirements(db, actor, policy, decision.replaces_ids)
                for (policy, _), decision in zip(pending, decisions)}
    retired_ids = {old_id for (policy, _), decision in zip(pending, decisions)
                   for old_id in ((set(decision.replaces_ids) - deferred[policy.id]) |
                                  set(policy.definition.get('merged_ids') or []) |
                                  ({policy.definition['replaces_id']} if policy.definition.get('replaces_id') else set()))}
    entries = {policy.definition['calendar_entry_id'] for policy, _ in pending if policy.definition.get('calendar_entry_id')}
    if entries:
        retired_ids.update(p.id for p in policies_with_status(db, actor, 'active')
                           if p.definition.get('calendar_entry_id') in entries)
    # Reject protected personal targets before receipt verification can evaluate a stale converted source.
    from .scheduling_facts import guard_goal_change
    for old_id in retired_ids:
        guard_goal_change(db, actor, [old_id])
    evidence = _activation_phase(db, 'receipts', require_context_receipts, db, actor, pending, decisions,
                                 compare_problems=True)
    return {'stamp': stamp,
            'policy_ids': [policy.id for policy, _ in pending],
            'evidence': evidence, 'deferred_retirements': deferred,
            'phase_timings': dict(activation_phase_timings(db))}


def activate_policies(db, actor, commands, require_checks=False):
    """Apply the same lifecycle and independence checks to single and combined approvals."""
    from .scheduling_facts import guard_goal_change
    db.info['_activation_timing'] = True
    activation_phase_timings(db)
    prepared = db.info.get('_activation_preparation')
    if prepared is not None and prepared.get('phase_timings'):
        activation_phase_timings(db).update(prepared['phase_timings'])
    if prepared is None:
        pending, decisions = _activation_inputs(db, actor, commands)
    else:
        require(_activation_stamp(db, actor) == prepared['stamp'], 'STALE_INPUTS',
                'The policy impact inputs changed; prepare the activation again', 409)
        pending, decisions = [], []
        for command in commands:
            value = s.PolicyActivationDecision.model_validate(command.payload)
            policy = scoped(db, m.Policy, command.target_id, actor)
            expected(policy, command.expected_revision)
            require(policy.status == 'proposed', 'WORKFLOW_STATE', 'Only a proposed policy can be activated', 409)
            pending.append((policy, value.reason))
            decisions.append(value)
        _require_catalogue_predecessors(db, actor, pending, decisions)
    check_ids = sorted({ident for decision in decisions for ident in decision.check_job_ids})
    if prepared is not None:
        require([p.id for p, _ in pending] == prepared['policy_ids'], 'STALE_INPUTS',
                'The policy proposal changed; prepare the activation again', 409)
        evidence = prepared['evidence']
    elif require_checks or check_ids or (db.info.get('bulk') or {}).get('approval_context'):
        evidence = _activation_phase(db, 'receipts', require_context_receipts, db, actor, pending, decisions,
                                     compare_problems=True)
    else:
        # An unchecked approval still has to identify a unique scheduled transfer. Staffing
        # shortages can be repaired later in the draft, but the mapping itself must be clear.
        handovers = [policy for policy, _ in pending if policy.definition['rule'].get('id') == 'handover_overlap']
        if handovers:
            for impact in policy_impact(db, actor, handovers, details=False):
                for finding in finding_observations(impact):
                    require(finding['code'] != 'HANDOVER_AMBIGUOUS', 'HANDOVER_AMBIGUOUS',
                            finding['message'], 409, {'workspace_id': impact['workspace_id']})
        evidence = []
    repair = any(row.get('repair_evidence') for row in evidence)
    if prepared is not None and repair and check_ids:
        from .rule_effects import CHECK_RECEIPT, disputed_receipts
        from apps.api.snapshots import currency_hint
        jobs = [scoped(db, m.Job, ident, actor, options=CHECK_RECEIPT) for ident in check_ids]
        hints = {row['workspace_id']: currency_hint(db, scoped(db, m.Workspace, row['workspace_id'], actor))
                 for row in evidence if row.get('workspace_id')}
        disputes = disputed_receipts(db, jobs, hints)
        for job in jobs:
            require(job.id not in disputes, 'RULE_INTRODUCES_CONFLICT',
                    'Resolve conflicting check evidence before deciding', 409,
                    {'workspace_id': job.workspace_id, 'check_job_id': job.id})
    for (policy, _), value in zip(pending, decisions):
        _activation_independence(db, actor, policy, value, repair=repair)
    # Retire the copies being replaced before activating their successors. `replaced`: the rules
    # retired here that retiring the new rule does not bring back by itself (Undo restores them; grouped rules come
    # back with the retire).
    replaced, retired_history, pending_retirements = [], [], []
    for (policy, reason), value in zip(pending, decisions):
        deferred = (prepared['deferred_retirements'][policy.id] if prepared is not None else
                    deferred_activation_retirements(db, actor, policy, value.replaces_ids))
        for old_id in dict.fromkeys(value.replaces_ids):
            old = scoped(db, m.Policy, old_id, actor)
            require(old.status == "active", "WORKFLOW_STATE", "Only an active rule can be replaced", 409)
            require(old.definition["rule"]["kind"] == policy.definition["rule"]["kind"], "REPLACEMENT_KIND",
                    "A rule can only replace active rules of the same type", 422)
            if old_id in deferred:
                waiting = policy_transition(db, actor, Line(
                    kind='policy.retire', target_id=old.id, expected_revision=old.revision,
                    payload={'reason': reason}), start_retirement=True)
                pending_retirements.append({**waiting, 'replacement_id': policy.id})
                continue
            guard_goal_change(db, actor, [old.id])
            old.status, old.active = "retired", False
            advance_revision(db, old)
            retired_history.append(("policy", old, history_reason(f"Replaced by {policy.name}: {reason}"), {"retired_by": policy.id}))
            replaced.append(old)
        # A template retires the near-duplicate rules it was grouped from (those still active).
        merged = policy.definition.get("merged_ids") or []
        for old_id in merged:
            old = scoped(db, m.Policy, old_id, actor)
            if old.status == "active":
                guard_goal_change(db, actor, [old.id])
                old.status, old.active = "retired", False
                advance_revision(db, old)
                # Which version retired it: only retiring that version brings it back (retirement_brings_back).
                retired_history.append(("policy", old, history_reason(f"{MERGED_INTO if len(merged) > 1 else CHANGED_INTO}{policy.name}: {reason}"),
                                        {"retired_by": policy.id}))
        # A new version replaces the rule it changes; one protected-time rule per academic calendar entry.
        entry, previous = policy.definition.get("calendar_entry_id"), policy.definition.get("replaces_id")
        if entry or previous:
            for old in policies_with_status(db, actor, "active"):
                if old.id == policy.id:
                    continue
                if old.id == previous and old.kind == policy.kind or entry and old.definition.get("calendar_entry_id") == entry:
                    guard_goal_change(db, actor, [old.id])
                    old.status, old.active = "retired", False
                    advance_revision(db, old)
                    retired_history.append(("policy", old, history_reason(f"Replaced by {policy.name}: {reason}"), {"retired_by": policy.id}))
                    replaced.append(old)
    history_many(db, actor, retired_history)
    if retired_history and db.info.get("bulk"):
        # The active catalogue uniqueness constraint needs retirements written before replacement activations.
        db.flush()
    from .leadership import activate_conversion
    for policy, _ in pending:
        activate_conversion(db, actor, policy)
    for policy, reason in pending:
        policy.status, policy.approved_by = "active", actor.identity_id
        advance_revision(db, policy)
    history_many(db, actor, [("policy", policy, reason) for policy, reason in pending],
                 snapshot_extra={'approval_transition': True})
    from .common import outbox
    for policy, _ in pending:
        outbox(db, actor, f"rule:{policy.id}:{policy.revision}", "rule", {"policy_id": policy.id})
    bump_inputs(db, actor)
    return {"records": [record(p) for p, _ in pending], "impact": [], "replaced": [record(p) for p in replaced],
            **({"pending_retirements": pending_retirements} if pending_retirements else {}),
            "context_checks": check_ids,
            "context_check_evidence": evidence,
            "unresolved_acknowledged": bool(evidence) and all(d.acknowledge_unresolved for d in decisions)}


def decline_policy(db, actor, command):
    """A proposed rule that should never apply is declined (kept in history, shown with retired rules)."""
    require_role(actor, "approver", "coordinator", "admin")
    value = s.Decision.model_validate(command.payload)
    policy = scoped(db, m.Policy, command.target_id, actor)
    expected(policy, command.expected_revision)
    require(policy.status == "proposed", "WORKFLOW_STATE", "Only a proposed rule can be declined", 409)
    policy.status, policy.active = "retired", False
    advance_revision(db, policy)
    history(db, actor, "policy", policy, value.reason)
    from .common import outbox
    outbox(db, actor, f"rule:{policy.id}:{policy.revision}", "rule", {"policy_id": policy.id})
    return {"record": record(policy)}


def restore_proposal(db, actor, command):
    """Undo a decline as a waiting proposal, preserving independent activation."""
    require_role(actor, "approver", "coordinator", "admin")
    value = s.Decision.model_validate(command.payload)
    policy = scoped(db, m.Policy, command.target_id, actor)
    expected(policy, command.expected_revision)
    require(policy.status == "retired" and policy.approved_by is None, "WORKFLOW_STATE",
            "Only a declined proposal can be put back for approval", 409)
    previous = history_version(db, actor, "policy", policy.id, policy.revision - 1)
    require(previous is not None and previous.snapshot.get("status") == "proposed", "WORKFLOW_STATE",
            "The previous proposal state is unavailable; propose the rule again", 409)
    require_policy_version(db, actor, policy.definition, retained=[policy])
    if policy.kind == "catalogue":
        from .rule_catalogue import catalogue_version, waiting_proposal
        require(waiting_proposal(db, actor, policy.definition["rule"]["id"]) is None, "PROPOSAL_WAITING",
                "A change to this rule is already waiting for approval; approve or decline it first", 409)
        current = catalogue_version(db, actor, policy.definition["rule"]["id"], "active")
        require(current is None or current.id in (policy.definition.get("merged_ids") or []), "STALE_REVISION",
                "This rule changed since you opened it; reload and try again", 409)
        from types import SimpleNamespace
        restored = SimpleNamespace(id=policy.id, starts_on=policy.starts_on, ends_on=policy.ends_on,
                                   active=previous.snapshot["active"], definition=policy.definition)
        rule_numbers.require_number(db, actor, restored, policy.definition.get("merged_ids") or ([current.id] if current else []))
        if db.info.get("bulk"):
            # Release any earlier waiting proposal in the database before restoring this one.
            db.flush()
    policy.status, policy.active = "proposed", previous.snapshot["active"]
    advance_revision(db, policy)
    history(db, actor, "policy", policy, value.reason)
    from .common import outbox
    outbox(db, actor, f"rule:{policy.id}:{policy.revision}", "rule", {"policy_id": policy.id})
    return {"record": record(policy)}


def activate_many(db, actor, command):
    return activate_policies(db, actor, _activation_commands(command))


def transition_approval_state(db, actor, policy, *, excluded=(), signer=None, include_creator=False):
    """Replay eligible votes, or one signer's votes for Undo even if their authority changed."""
    proposers = set(excluded)
    if policy.created_by and not include_creator:
        proposers.add(independence.person_key(db, policy.created_by))
    kind = "policy_transition_approval"
    H = m.DefinitionHistory
    scope = (H.department_id == actor.department_id, H.kind == kind, H.object_id == policy.id)
    last_revision = db.scalar(select(func.max(H.object_revision)).where(*scope)) or 0
    approvals = list(db.scalars(select(H).where(*scope, H.snapshot["policy_revision"].as_integer() == policy.revision)
        .order_by(H.object_revision)))
    pending = [row for row in db.new if isinstance(row, H)
        and row.department_id == actor.department_id and row.kind == kind and row.object_id == policy.id]
    approvals.extend(pending)
    approved = {}
    for approval in approvals:
        value = approval.snapshot
        if value.get("policy_revision") != policy.revision:
            continue
        # The approver completing activation Undo can differ from the original signer.
        voter = value["approved_by"] if value.get("withdrawn") else approval.actor_id
        if signer is not None and voter != signer:
            continue
        identity = db.get(m.Identity, voter)
        person = independence.person_key(db, voter)
        key = (value["action"], person)
        if value.get("withdrawn"):
            if (key in approved and approved[key].actor_id == voter
                    and approved[key].snapshot["decision_hash"] == value["decision_hash"]):
                approved.pop(key)
        elif signer is not None or (identity is not None and not identity.disabled and person not in proposers
                and "approver" in current_roles(db, voter, actor.department_id)):
            # A newer effects decision supersedes the person's old vote, even if effects later change back.
            approved[key] = approval
    return max([last_revision, *(row.object_revision for row in pending)]), approved


def _safety_retirement(policy):
    definition = policy['definition']
    if not s.safety_rule(definition):
        return False
    if policy['kind'] == 'catalogue':
        definition = {**definition, 'rule': {**definition['rule'], 'on': True}}
    return any(mandatory_safety_copies(
        [{**policy, 'definition': definition, 'active': True, 'status': 'active'}]))


def transition_approvals_required(configured, policy, action):
    return max(configured, 2) if action == 'retire' and _safety_retirement(policy) else configured


def _retirement_effects(restoring, *, retirement_reason=None):
    return {"restoring": [(old.id, old.revision) for old, _ in restoring],
            "retirement_reason": retirement_reason}


def retirement_decision_hash(restoring, *, retirement_reason=None):
    return snapshot_hash(_retirement_effects(restoring, retirement_reason=retirement_reason))


def transition_approval(db, actor, policy, action, reason, effects, *, excluded=(), minimum=1, start_only=False):
    configured = db.get(m.Department, actor.department_id).policy_retire_approvals_required
    view = record(policy)
    required = max(minimum, transition_approvals_required(configured, view, action))
    explicit_excluded = set(excluded)
    proposers = set(explicit_excluded)
    creator_person = independence.person_key(db, policy.created_by) if policy.created_by else None
    if creator_person:
        proposers.add(creator_person)
    reviewer = independence.person_key(db, actor.identity_id)
    safety = s.safety_rule(policy.definition)
    safety_multi_approval = action == 'retire' and required >= 2 and _safety_retirement(view)
    creator_can_approve = (
        safety_multi_approval
        and creator_person is not None
        and reviewer == creator_person
        and reviewer not in explicit_excluded
    )
    if action == 'retire' and reviewer in proposers and _safety_retirement(view) and not creator_can_approve:
        _require_independent_safety_change(True)
    if creator_can_approve:
        require("approver" in current_roles(db, actor.identity_id, actor.department_id), "ROLE_REQUIRED",
                "An approver role is required to record a safety-rule retirement approval", 403)
    else:
        independence.ensure(db, actor, "rule.activate", reviewer not in proposers,
            "You created this rule, so another distinct approver is required", reason, policy.id,
            allow_self_approval=required == 1 and (
                not safety or independence.permission_for(db, actor, "rule.activate") is not None))
    if not start_only and (trial := db.info.get("bulk", {}).get("policy_undo_trial")):
        trial["required"] = max(trial["required"], required)
        trial["excluded"].update(explicit_excluded if safety_multi_approval else proposers)
        trial["effects"].append(effects)
        return None
    if not start_only and (approval := db.info.get("bulk", {}).get("policy_undo_approval")):
        return {**approval, "policy_revision": policy.revision, "action": action}
    if required == 1:
        return None
    decision_hash = snapshot_hash(effects)
    last_revision, votes = transition_approval_state(db, actor, policy, excluded=excluded,
                                                     include_creator=safety_multi_approval)
    approved = {key[1]: row.actor_id for key, row in votes.items()
        if key[0] == action and row.snapshot["decision_hash"] == decision_hash}
    recorded_vote = {}
    if not start_only or not approved:
        require(reviewer not in approved, "DUPLICATE_REVIEWER",
                f"You already recorded {len(approved)} of {required} approvals", 409)
        from apps.api.version import release_evidence
        definition = policy.definition if isinstance(policy.definition, dict) else {}
        scope = definition.get("scope") if isinstance(definition.get("scope"), dict) else {}
        from packages.domain.input_manifest import digest
        approval_evidence = {
            "release": release_evidence(),
            "rule": {
                "version": policy.revision, "revision": policy.revision,
                "effective": {"starts_on": policy.starts_on.isoformat(),
                              "ends_on": policy.ends_on.isoformat() if policy.ends_on else None},
                "scope_digest": digest(scope),
                "predecessor_ids": sorted({ident for ident in (definition.get("replaces_id"), *(definition.get("merged_ids") or ())) if isinstance(ident, str)}),
                "successor_ids": [],
                "impact_summary": {"action": action, "kind": policy.kind,
                                   "severity": definition.get("severity"),
                                   "safety": bool(s.safety_rule(definition))},
                "source": {"kind": "policy", "id": policy.id},
            },
        }
        db.add(m.DefinitionHistory(department_id=actor.department_id, kind="policy_transition_approval", object_id=policy.id,
            object_revision=last_revision + 1,
            snapshot={"policy_revision": policy.revision, "action": action, "decision_hash": decision_hash,
                      "approved_by": actor.identity_id, "approval_evidence": approval_evidence}, actor_id=actor.identity_id, reason=reason,
            batch_id=db.info.get("bulk", {}).get("batch_id")))
        approved[reviewer] = actor.identity_id
        if start_only:
            recorded_vote["recorded_vote_revision"] = last_revision + 1
    return {"approvals_required": required, "approvals_received": len(approved), "complete": len(approved) >= required,
            "policy_revision": policy.revision, "action": action, "approved_by": sorted(approved.values()),
            **recorded_vote}


def _project_pending_retirement(votes, required, policy_revision, *, decision_hash=None):
    groups = {}
    for (action, person), row in votes.items():
        if action != "retire":
            continue
        group_hash = row.snapshot.get("decision_hash")
        approved, latest = groups.setdefault(group_hash, ({}, 0))
        approved[person] = row.actor_id
        groups[group_hash] = (approved, max(latest, row.object_revision))
    incomplete = [
        (latest, group_hash, approved)
        for group_hash, (approved, latest) in groups.items()
        if 0 < len(approved) < required
    ]
    if not incomplete:
        return None
    if decision_hash is not None:
        chosen = next((approved for _, group_hash, approved in incomplete if group_hash == decision_hash), None)
    else:
        _, _, chosen = max(incomplete, key=lambda item: (item[0], item[1] or ""))
    if not chosen:
        return None
    return {
        "action": "retire",
        "approvals_received": len(chosen),
        "approvals_required": required,
        "approved_by": sorted(chosen.values()),
        "policy_revision": policy_revision,
    }


def pending_transition_approvals(db, actor, policies, *, decision_hashes=None):
    """Return current incomplete retirement votes keyed by policy id in batched queries."""
    active_policies = [policy for policy in policies if policy.status == "active"]
    if not active_policies:
        return {}
    configured = db.get(m.Department, actor.department_id).policy_retire_approvals_required
    candidates = {}
    for policy in active_policies:
        view = record(policy)
        required = transition_approvals_required(configured, view, "retire")
        if required >= 2:
            candidates[policy.id] = (policy, required, _safety_retirement(view))
    if not candidates:
        return {}
    H = m.DefinitionHistory
    kind = "policy_transition_approval"
    by_policy = {policy_id: [] for policy_id in candidates}
    base_query = select(H).where(
        H.department_id == actor.department_id,
        H.kind == kind,
    ).order_by(H.object_id, H.object_revision)
    chunk_size = common.sql_in_read_chunk_size(db)
    for batch in common.chunked_ids(sorted(candidates), chunk_size, db=db):
        for row in db.scalars(base_query.where(H.object_id.in_(batch))):
            policy, _, _ = candidates[row.object_id]
            if row.snapshot.get("policy_revision") == policy.revision:
                by_policy[row.object_id].append(row)
    pending_new = [
        row for row in db.new
        if isinstance(row, H) and row.department_id == actor.department_id and row.kind == kind
        and row.object_id in candidates
    ]
    for row in sorted(pending_new, key=lambda item: item.object_revision):
        policy, _, _ = candidates[row.object_id]
        if row.snapshot.get("policy_revision") == policy.revision:
            by_policy[row.object_id].append(row)
    with_rows = {pid: rows for pid, rows in by_policy.items() if rows}
    if not with_rows:
        return {}
    voter_ids = set()
    identity_ids = set()
    for pid, rows in with_rows.items():
        policy, _, include_creator = candidates[pid]
        if policy.created_by and not include_creator:
            identity_ids.add(policy.created_by)
        for row in rows:
            voter = row.snapshot["approved_by"] if row.snapshot.get("withdrawn") else row.actor_id
            voter_ids.add(voter)
            identity_ids.add(voter)
    identities = {}
    for batch in common.chunked_ids(sorted(identity_ids), chunk_size, db=db):
        for ident in db.scalars(select(m.Identity).where(m.Identity.id.in_(batch))):
            identities[ident.id] = ident
    for row in db.new:
        if isinstance(row, m.Identity) and row.id in identity_ids:
            identities[row.id] = row

    def _person_key(ident_id):
        ident = identities.get(ident_id)
        return "person:" + ident.person_id if ident and ident.person_id else "identity:" + ident_id

    from apps.api.auth import roles_of
    roles_by_voter = {}
    for batch in common.chunked_ids(sorted(voter_ids), chunk_size, db=db):
        roles_by_voter.update(roles_of(db, actor.department_id, batch))
    hashes = decision_hashes or {}
    result = {}
    for pid, rows in with_rows.items():
        policy, required, include_creator = candidates[pid]
        proposers = set()
        if policy.created_by and not include_creator:
            proposers.add(_person_key(policy.created_by))
        approved = {}
        for row in rows:
            value = row.snapshot
            voter = value["approved_by"] if value.get("withdrawn") else row.actor_id
            ident = identities.get(voter)
            person = _person_key(voter)
            key = (value["action"], person)
            if value.get("withdrawn"):
                if (key in approved and approved[key].actor_id == voter
                        and approved[key].snapshot["decision_hash"] == value["decision_hash"]):
                    approved.pop(key)
            elif (ident is not None and not ident.disabled and person not in proposers
                    and "approver" in roles_by_voter.get(voter, frozenset())):
                approved[key] = row
        pending = _project_pending_retirement(
            approved, required, policy.revision, decision_hash=hashes.get(pid))
        if pending is not None:
            result[pid] = pending
    return result


def pending_transition_approval(db, actor, policy, *, decision_hash=None):
    """Return the current incomplete retirement vote, if one is recorded for this revision."""
    hashes = {policy.id: decision_hash} if decision_hash is not None else None
    return pending_transition_approvals(db, actor, [policy], decision_hashes=hashes).get(policy.id)


def withdraw_transition_approval(db, actor, command, *, activation_vote=None):
    """Withdraw one's own pending vote, or the exact vote bound to an authorized activation Undo."""
    require_role(actor, "approver")
    value = s.Decision.model_validate(command.payload)
    policy = scoped(db, m.Policy, command.target_id, actor)
    action = {"active": "retire", "retired": "restore"}.get(policy.status)
    configured = db.get(m.Department, actor.department_id).policy_retire_approvals_required
    include_creator = (
        action == "retire"
        and transition_approvals_required(configured, record(policy), action) >= 2
        and _safety_retirement(record(policy))
    )
    if activation_vote is None:
        expected(policy, command.expected_revision)
        last_revision, votes = transition_approval_state(db, actor, policy, include_creator=include_creator)
        vote = next((row for key, row in votes.items() if key[0] == action and row.actor_id == actor.identity_id), None)
        require(vote is not None, "WORKFLOW_STATE", "There is no approval of yours waiting to withdraw", 409)
    else:
        if action != "retire":
            return None
        signer, revision = activation_vote
        last_revision, votes = transition_approval_state(db, actor, policy, signer=signer,
                                                         include_creator=include_creator)
        vote = next((row for key, row in votes.items() if key[0] == action and row.object_revision == revision), None)
        if vote is None:
            return None
    # The shared history sequence is the optimistic token: a racing vote rolls back on its unique constraint.
    db.add(m.DefinitionHistory(department_id=actor.department_id, kind=vote.kind, object_id=policy.id,
        object_revision=last_revision + 1, snapshot={**vote.snapshot, "withdrawn": True},
        actor_id=actor.identity_id, reason=value.reason, batch_id=db.info.get("bulk", {}).get("batch_id")))
    return {"record": record(policy), "withdrawn": action}


def _withdraw_activation_retirement_votes(db, actor, votes, reason):
    from .audit_log import command_event

    batch = db.info["bulk"]
    source = db.get(m.CommandReceipt, batch["undo_source"])
    for policy_id, revision in votes.items():
        withdrawal = withdraw_transition_approval(db, actor, Line(target_id=policy_id, payload={"reason": reason}),
                                                  activation_vote=(source.actor_id, revision))
        if withdrawal:
            db.add(command_event(db, "policy.withdraw_approval", withdrawal, department_id=actor.department_id,
                actor_id=actor.identity_id, target_id=policy_id, reason=reason,
                correlation_id=db.info.get("correlation_id") or "bulk-preview", detail={
                    "batch_id": batch["batch_id"], "receipt_id": db.info.get("receipt_id"),
                    "activation_receipt_id": source.id, "vote_revision": revision}))


def policy_transition(db, actor, command, *, start_retirement=False):
    require_role(actor, "approver")
    if command.kind == "policy.activate":
        result = activate_policies(db, actor, [command])
        return {**result, "record": result["records"][0]}
    retirement_reason, retirement_votes = None, {}
    if command.kind == "policy.retire" and (db.info.get("bulk") or {}).get("undo_source"):
        class RetirementUndo(RetireDecision):
            retirement_reason: s.Reason | None = None
            retirement_votes: dict[s.ID, int] = s.Field(default_factory=dict)

        value = RetirementUndo.model_validate(command.payload)
        retirement_reason = value.retirement_reason
        retirement_votes = value.retirement_votes
    else:
        value = (RetireDecision if command.kind == "policy.retire" else RestoreDecision
                 if command.kind == "policy.restore" else s.Decision).model_validate(command.payload)
    policy = scoped(db, m.Policy, command.target_id, actor)
    expected(policy, command.expected_revision)
    if command.kind == "policy.restore":
        return restore_policy(db, actor, policy, value.reason, shown=value.retiring)
    require(policy.status == "active", "WORKFLOW_STATE", "Only an active policy can be retired", 409)
    # The reasons an activation writes when it retires the versions it groups or changes are its own: a retirement by
    # hand never reads as one.
    require(retirement_reason is not None or not value.reason.startswith((MERGED_INTO, CHANGED_INTO)), "RESERVED_REASON",
            f'A retirement reason cannot start with "{MERGED_INTO.strip()}" or "{CHANGED_INTO.strip()}"; say why in other '
            "words", 422)
    # Undo a grouping: the rules this template retired apply again, as they were approved. An Undo's retire (its own
    # reason) brings back nothing, unless it names what it brings back: the Undo of a restore. An Undo reverses only its
    # own change: it brings back what this rule itself retired, never what an earlier version of it did.
    restoring, before, _ = retirement_plan(
        db, actor, policy, retirement_reason or value.reason, value.brings_back,
        nothing=retirement_reason is not None and value.brings_back is None,
        own_only=bool((db.info.get("bulk") or {}).get("undo_source")))
    approval = transition_approval(db, actor, policy, "retire", value.reason,
        _retirement_effects(restoring, retirement_reason=retirement_reason),
        minimum=2 if start_retirement else 1, start_only=start_retirement)
    if approval and (start_retirement or not approval["complete"]):
        return {"record": record(policy), "impact": [], "restored_ids": [], "restored": [], "approval": approval}
    if retirement_votes:
        _withdraw_activation_retirement_votes(db, actor, retirement_votes, value.reason)
    retirement = {'retirement_approvers': approval['approved_by']} if policy.active and approval else None
    # Who retired it: by hand (None), or, for a bulk Undo retiring a version a retirement brought back, that rule again
    # as the version's history says (never as the Undo's payload says), so retiring that rule again brings it back.
    if retirement_reason is None:
        retirement = {**(retirement or {}), "retired_by": None}
    elif common.RULE_PROVENANCE_WRITER:
        last = _history_rows(db, actor, [policy]).get(policy.id)
        # Absence in the previous format is unknown, distinct from an explicit retirement by hand.
        if last is not None and last.snapshot.get("restored_by"):
            retirement = {**(retirement or {}), "retired_by": last.snapshot["restored_by"]}
    policy.status, policy.active = "retired", False
    impact = []
    advance_revision(db, policy)
    history(db, actor, "policy", policy, retirement_reason or value.reason, snapshot_extra=retirement)
    restored = []
    if restoring:
        returning = [old for old, _ in restoring]
        # Each comes back in force as approved before its retirement (retirement_plan read it, and checked its
        # references, before any vote); seeded lines and history are each read or written once for all of them.
        if db.info.get("bulk"):
            db.flush()
        for old in returning:
            old.status, old.active = "active", before[old.id].snapshot["active"]
        advance_revisions(db, returning)
        # Provenance: restoring `policy` (its retirement's Undo) retires exactly the versions recorded here again.
        history_many(db, actor, [("policy", old, history_reason(f"Restored because {policy.name} was retired: {value.reason}"))
                                 for old in returning], snapshot_extra={"restored_by": policy.id})
        restored = [{**record(old), "retirement_reason": last.reason} for old, last in restoring]
    bump_inputs(db, actor)
    return {"record": record(policy), "impact": impact, "restored_ids": [row["id"] for row in restored],
            "restored": restored, **({"approval": approval} if approval else {})}


def retirement_plan(db, actor, policy, reason, shown=None, *, nothing=False, own_only=False):
    """What retiring `policy` does, or why it is refused, decided before any vote: one decision for the retire and its
    confirmation (GET /api/policies/{id}/retirement). Refused while personal targets depend on it (or on what it replaced),
    when it would bring back other versions than `shown` (STALE_PREVIEW), a version no longer admitted after a catalogue
    conversion, one whose approved state before its retirement is unavailable or whose date sets are gone. `nothing`: it
    brings nothing back (an Undo's own retire). A version that would be a mandatory limit without a number stays retired:
    the retire still goes through, but an Undo, or a retire that names that version, is refused. Returns the versions it
    brings back, each with its retirement, the state each had before it, and the versions that stay retired for that."""
    from .scheduling_facts import guard_goal_change
    guard_goal_change(db, actor, [policy.id])
    restoring = [] if nothing else retirement_brings_back(db, actor, policy, reason, own_only=own_only)
    numberless = rule_numbers.without_number(db, actor, [old for old, _ in restoring], [policy.id])
    if numberless and own_only or {old.id for old in numberless}.intersection(version.id for version in shown or ()):
        rule_numbers.refuse_return()
    restoring = [row for row in restoring if row[0] not in numberless]
    returning = [old for old, _ in restoring]
    require_shown(shown, returning)
    if not returning:
        return restoring, {}, numberless
    # A predecessor could have been restored independently while its successor was grouped.
    related = restore_related(db, actor, returning)
    require_restorable(returning, [], [row for row in related if row.id != policy.id])
    require_policy_version(db, actor, *(old.definition for old in returning), retained=returning)
    before = states_before_retirement(db, actor, returning)
    from .date_sets import check_policy_references_many
    check_policy_references_many(db, actor, [old.definition for old in returning])
    return restoring, before, numberless


class RetireDecision(s.Decision):
    """A retire. `brings_back`: the versions (id and revision) its confirmation (GET /api/policies/{id}/retirement) or
    the Undo it is said come back; it refuses, changing nothing, when it would bring back others. As many as a grouped
    rule replaces."""
    brings_back: list[s.RevisionRef] | None = s.Field(default=None, max_length=s.MAX_MERGED_RULES)


class RestoreDecision(s.Decision):
    """A restore. `retiring`: the versions (id and revision) its confirmation (GET /api/policies/{id}/restoration) or
    the Undo it is said are retired again; it refuses, changing nothing, when it would retire others. As many as a
    grouped rule replaces."""
    retiring: list[s.RevisionRef] | None = s.Field(default=None, max_length=s.MAX_MERGED_RULES)


def require_shown(shown, rows):
    require(shown is None or sorted((v.id, v.revision) for v in shown) == sorted((r.id, r.revision) for r in rows),
            "STALE_PREVIEW", "The rules changed since this was shown (or the reason changes what happens), so nothing "
            "was changed. Open it again to see what it does now.", 409)


def _members(db, actor, ids):
    """The department's versions with these ids, by id (one read)."""
    return {row.id: row for row in db.scalars(select(m.Policy).where(
        m.Policy.department_id == actor.department_id, m.Policy.id.in_(list(ids) or [""])))}


def _history_rows(db, actor, rows, back=0):
    """Each version's history row `back` revisions before its current one, by id: stored, pending or queued by a bulk
    change, as `history_version` reads one (one read for all of them)."""
    found = _history_at(db, actor, {(row.id, row.revision - back) for row in rows})
    return {object_id: h for (object_id, _), h in found.items()}


def _history_at(db, actor, wanted):
    """The history rows of these (id, revision) pairs, by pair: stored, pending or queued by a bulk change (one read)."""
    from types import SimpleNamespace
    found = {(h.object_id, h.object_revision): h for h in db.scalars(select(m.DefinitionHistory).where(
        m.DefinitionHistory.department_id == actor.department_id, m.DefinitionHistory.kind == "policy",
        tuple_(m.DefinitionHistory.object_id, m.DefinitionHistory.object_revision).in_(sorted(wanted) or [("", 0)])))}
    found.update({(h.object_id, h.object_revision): h for h in db.new if isinstance(h, m.DefinitionHistory)
                  and h.department_id == actor.department_id and h.kind == "policy"
                  and (h.object_id, h.object_revision) in wanted})
    for kind, row, reason, snapshot in (db.info.get("bulk") or {}).get("history", []):
        if kind == "policy" and row.department_id == actor.department_id and (row.id, snapshot["revision"]) in wanted:
            found[(row.id, snapshot["revision"])] = SimpleNamespace(snapshot=snapshot, reason=reason)
    return found


def _retirement_receipts(db, actor, ids):
    """Explicit retire commands by exact version, including bulk rows. Group activation never issues one.
    Read through the department's indexed audit targets, not by scanning command payloads."""
    if not ids:
        return {}
    event, receipt = m.AuditEvent, m.CommandReceipt
    stored = db.scalars(select(receipt).where(receipt.department_id == actor.department_id,
        receipt.id.in_(select(event.detail["receipt_id"].as_string()).where(
            event.department_id == actor.department_id, event.target_id.in_(ids), event.action == "policy.retire"))))
    found = {}
    for source in stored:
        result = source.result
        if source.command_kind == "bulk.apply":
            replies = [part for item in result.get("items", []) for part in item.get("results", [])]
        else:
            replies = [result]
        for reply in replies:
            row = reply.get("record") or {}
            if row.get("id") in ids and row.get("status") == "retired" and "restored_ids" in reply:
                found[row["id"], row["revision"]] = (reply, source)
    return found


def _undone_retirements(receipts):
    """Match a returned member and its owner across the retirement and the applied inverse, by revision.
    An ordinary bulk retirement writes the batch reason to history. Only an authorized Undo can write the
    member's earlier reason instead. Its receipt retains the batch reason on the reverse restore item.
    The submitted command hash also covers optional defaults and preview evidence, so is not this proof."""
    reverses = {}
    for source in {source for _, source in receipts.values()}:
        undo = source.result.get("undo") or {}
        payload = undo.get("payload", {})
        if undo.get("kind") == "bulk.apply" and payload.get("undo_of") == source.id:
            reverses[source.id] = {(item.get("item_kind"), item.get("target_id"), item.get("expected_revision")):
                                    item.get("payload", {}) for item in payload["items"]}
    undone = set()
    returned = {}
    for (owner, revision), (reply, source) in sorted(receipts.items()):
        inverse = reverses.get(source.id, {})
        if ("policy.restore", owner, revision) not in inverse:
            continue
        # Compare reasons as submission validates them: a stored Undo reason may end in a space a cut left.
        reason = source.result["undo"]["payload"]["reason"].strip()
        # A redo restores members as separate operations. Follow only pairs proved on the preceding Undo,
        # and verify both revision-bound receipts anew at every step.
        members = [(row["id"], row["revision"], row.get("retirement_reason")) for row in reply.get("restored", [])]
        # The Undo of a restore (in the previous format) retires the owner and restores its members as separate
        # items, so the owner's retirement reports none. Its server-written inverse pairs them, each member
        # retired again at the reason of its earlier retirement, which no explicit retirement wrote.
        members = members or returned.get((owner, revision)) or [
            (ident, version, payload.get("retirement_reason")) for (kind, ident, version), payload in inverse.items()
            if kind == "policy.retire" and ident != owner and (ident, version - 1) not in receipts]
        for ident, version, retirement in members:
            key = ident, version + 1
            # An Undo writes a retirement reason back as validation strips it: compare without trailing space.
            if (not retirement or retirement.strip() == reason or key not in receipts
                    or (inverse.get(("policy.retire", ident, version), {}).get("retirement_reason") or "").rstrip()
                    != retirement.rstrip()):
                continue
            _, applied = receipts[key]
            redo = reverses.get(applied.id, {})
            if (applied.command_kind == "bulk.apply"
                    and redo.get(("policy.restore", *key), {}).get("reason", "").strip() == reason
                    and redo.get(("policy.retire", owner, revision + 1), {}).get("reason", "").strip() == reason):
                undone.add((*key, retirement.rstrip()))
                returned.setdefault((owner, revision + 2), []).append((ident, version + 2, retirement.rstrip()))
    return undone


def _legacy_retirement_matcher(db, actor, owner_ids, retired_ids):
    """Match the actual approval, excluding explicit retirements of that revision.
    A bulk Undo may explicitly re-retire a member, but must also restore its owner in that change."""
    approvals = _first_approved(db, actor, owner_ids)
    explicit = _retirement_receipts(db, actor, set(retired_ids) | set(owner_ids))
    undone = _undone_retirements(explicit)

    def matches(owner, prefix, old_id, row):
        key = (old_id, row.snapshot["revision"])
        if key in explicit and (*key, row.reason.rstrip()) not in undone:
            return False
        # An empty approval leaves just the colon after history_reason trims the separator.
        label = f"{prefix}{owner.name}:"
        if row.reason != label and not row.reason.startswith(label + " "):
            return False
        approval = approvals.get(owner.id)
        require(approval and approval.get("transition"), "RETIREMENT_OWNER_UNKNOWN",
                "The rule approval is unavailable. Review the versions individually.", 409)
        return row.reason.rstrip() == history_reason(f"{label} {approval['reason']}")
    return matches


def _legacy_group_owners(db, actor, lineage, legacy, last):
    matches = _legacy_retirement_matcher(db, actor, lineage, legacy)
    owners = {}
    for owner in lineage.values():
        merged = owner.definition.get("merged_ids") or []
        prefix = MERGED_INTO if len(merged) > 1 else CHANGED_INTO
        for old_id in set(legacy).intersection(merged):
            if matches(owner, prefix, old_id, last[old_id]):
                owners.setdefault(old_id, set()).add(owner.id)
    return owners


def retirement_brings_back(db, actor, policy, reason=None, *, own_only=False):
    """The versions retiring `policy` with `reason` brings back, each with the history row of its retirement: the one
    decision for a retire, its confirmation (GET /api/policies/{id}/retirement), its preview and its Undo. A version comes
    back when activating `policy` (or an earlier version it is a new version of: its lineage) retired it, no version
    approved later superseded it and no other rule in force replaced it. None when `policy` is retired because it has
    ended: the rules it replaced ended with it. `own_only`: only what `policy` itself retired (an Undo reverses exactly
    its own change, never its lineage's).

    Which rule retired a version is read from its retirement: the rule it records (None: retired by hand), or, in the
    previous history format, the activation and explicit command evidence (_legacy_group_owners). Conflicting
    claims refuse the retire rather than guessing."""
    if reason is not None and reason.startswith(ENDED_REASON):
        return []
    old_ids = list(dict.fromkeys(policy.definition.get("merged_ids") or []))
    if not old_ids:
        return []
    lineage = _lineage(db, actor, policy)
    superseded, later = superseded_versions(db, actor, policy, old_ids, set(lineage))
    members = _members(db, actor, [old_id for old_id in old_ids if old_id not in superseded])
    retired = [row for row in members.values() if row.status == "retired"]
    last = _history_rows(db, actor, retired)
    candidates = [old_id for old_id in old_ids if old_id in members and members[old_id].status == "retired"
                  and old_id in last and last[old_id].reason.startswith((MERGED_INTO, CHANGED_INTO))]
    legacy = [old_id for old_id in candidates if "retired_by" not in last[old_id].snapshot]
    owners = _legacy_group_owners(db, actor, lineage, legacy, last) if legacy else {}
    unknown = [members[old_id].name for old_id in legacy if any(old_id in _replaced_ids(other) for other in later)
               or own_only and any(other.id != policy.id and other.name == policy.name
                                   and old_id in _replaced_ids(other) for other in lineage.values())]
    require(not unknown, "RETIREMENT_OWNER_UNKNOWN", "Which rule retired " + ", ".join(f"{name!r}" for name in unknown)
            + " cannot be told from its history, so what retiring this rule brings back cannot be decided; retire it as "
            "ended (bringing nothing back) or retire and restore the versions individually", 409, {"policy_id": policy.id})

    def retired_by_lineage(old_id):
        row = last[old_id]
        accepted = {policy.id} if own_only else lineage
        if "retired_by" in row.snapshot:
            return row.snapshot["retired_by"] in accepted
        return any(owner in accepted for owner in owners.get(old_id, ()))
    back = [old_id for old_id in candidates if retired_by_lineage(old_id)]
    from .rule_family import require_all_back
    require_all_back(db, actor, policy, set(old_ids) - set(superseded) - set(back), members)
    return [(members[old_id], last[old_id]) for old_id in back]


def _lineage(db, actor, policy):
    """`policy` and the earlier versions it is a new version of (replaces_id, in turn), by id, each proven retired by the
    next: its retirement records that version or, in the previous history format, matches its approval and no other
    approved rule replaced it. A fixed number of reads whatever the depth; none for a rule that is no new version."""
    from sqlalchemy import exists, literal
    from apps.api.serialization import json_array_rows
    lineage = {policy.id: policy}
    start = policy.definition.get("replaces_id")
    if not start:
        return lineage
    previous = m.Policy.definition["replaces_id"].as_string()
    chain = select(m.Policy.id, previous.label("previous")).where(
        m.Policy.department_id == actor.department_id, m.Policy.id == start).cte("lineage", recursive=True)
    earlier = select(m.Policy.id, previous).where(m.Policy.department_id == actor.department_id,
                                                  m.Policy.id == chain.c.previous)
    chain = chain.union(earlier)
    rows = {row.id: row for row in db.scalars(select(m.Policy).where(m.Policy.id.in_(select(chain.c.id))))}
    rows.update((row.id, row) for row in [*db.new, *db.dirty] if isinstance(row, m.Policy) and row.id in rows)
    retirements = _history_rows(db, actor, [row for row in rows.values() if row.status == "retired"])
    named = set(rows)
    legacy = {ident for ident, row in retirements.items() if "retired_by" not in row.snapshot}
    if legacy:
        matches = _legacy_retirement_matcher(db, actor, named | {policy.id}, legacy)
    grouped = json_array_rows(db, m.Policy.definition["merged_ids"], "grouping_ids", strings=True)
    claimants = list(db.scalars(select(m.Policy).where(m.Policy.department_id == actor.department_id, or_(
        previous.in_(sorted(named)), exists(select(literal(1)).select_from(grouped).where(
            grouped.c.value.in_(sorted(named))).correlate(m.Policy)))))) if legacy else []
    current = policy
    while (earlier_id := current.definition.get("replaces_id")) and earlier_id not in lineage:
        row, retirement = rows.get(earlier_id), retirements.get(earlier_id)
        if row is None or row.status != "retired" or retirement is None:
            break
        if "retired_by" in retirement.snapshot:
            if retirement.snapshot["retired_by"] != current.id:
                break
        elif not matches(current, "Replaced by ", earlier_id, retirement) or any(
                other.id not in (earlier_id, current.id) and other.approved_by is not None
                and earlier_id in _replaced_ids(other) for other in claimants):
            break
        lineage[earlier_id] = row
        current = row
    return lineage


def _first_approved(db, actor, ids):
    """Each version's first approval (its first history row in force), by id: its place in the department's order of
    writes when recorded (`approval_order`, common.history_many), when it was stored, or its position among the
    history this request has written but not stored (pending, or queued by a bulk change). One read for all of them;
    approved_later compares two."""
    ids = set(ids)
    first = {}
    for row in db.scalars(select(m.DefinitionHistory).where(
            m.DefinitionHistory.department_id == actor.department_id, m.DefinitionHistory.kind == "policy",
            m.DefinitionHistory.object_id.in_(sorted(ids) or [""])).order_by(m.DefinitionHistory.object_revision)):
        if row.object_id not in first and row.snapshot.get("status") == "active":
            first[row.object_id] = {"order": row.snapshot.get("approval_order"), "at": row.created_at,
                                    "transition": row.snapshot.get("approval_transition"), "reason": row.reason}
    unstored = [(h.object_id, h.snapshot, h.reason) for h in db.new if isinstance(h, m.DefinitionHistory)
                and h.department_id == actor.department_id and h.kind == "policy"] + [
        (row.id, snapshot, reason) for kind, row, reason, snapshot in (db.info.get("bulk") or {}).get("history", [])
        if kind == "policy" and row.department_id == actor.department_id]
    for position, (object_id, snapshot, reason) in enumerate(unstored):
        if object_id in ids and object_id not in first and snapshot.get("status") == "active":
            first[object_id] = {"order": snapshot.get("approval_order"), "unstored": position,
                                "transition": snapshot.get("approval_transition"), "reason": reason}
    return first


def approved_later(one, other):
    """Whether approval `one` came after `other` (each as _first_approved gives it), or None when that cannot be
    proven: by their places in the department's order of writes when both have one, by their positions when both
    are unstored, else by when they were stored when both were and not at the same moment."""
    if one["order"] is not None and other["order"] is not None:
        return tuple(one["order"]) > tuple(other["order"])
    if "unstored" in one and "unstored" in other:
        return one["unstored"] > other["unstored"]
    if "unstored" in one or "unstored" in other:
        # Written by this request (stored when it commits): after everything already stored.
        return "unstored" in one
    if one["at"] == other["at"]:
        return None
    return one["at"] > other["at"]


def superseded_versions(db, actor, policy, old_ids, lineage=()):
    """The versions `policy` replaced that retiring it must not bring back, by approval order: all of them when a later
    approved version replaced `policy` itself, and each one another version replaced after `policy` was approved. A
    version approved earlier that replaced one of them first (before that one came back) supersedes nothing now. Only
    the versions that replaced `policy` or one of them are read (by their replaced ids, in the database), of any kind:
    activating a version retires every version it lists whatever its kind (a catalogue version replaces legacy rules).
    With them, the other approved versions that replaced one of them (`lineage`, the earlier versions `policy` is a new
    version of, excepted)."""
    if not old_ids:
        return set(), []
    from sqlalchemy import exists, literal
    from apps.api.serialization import json_array_rows
    named = {policy.id, *old_ids}
    replaced = json_array_rows(db, m.Policy.definition["merged_ids"], "replaced_ids", strings=True)
    # Whether each is approved is read as this request leaves it: a bulk change does not flush an approval it has made
    # (nor a version it has created) before a later item reads it, so the stored status alone would miss it.
    stored = db.scalars(select(m.Policy).where(
        m.Policy.department_id == actor.department_id, m.Policy.id != policy.id,
        or_(exists(select(literal(1)).select_from(replaced).where(replaced.c.value.in_(sorted(named)))
                   .correlate(m.Policy)),
            m.Policy.definition["replaces_id"].as_string().in_(sorted(named))))).all()
    unstored = [row for row in [*db.new, *db.dirty] if isinstance(row, m.Policy) and row.department_id == actor.department_id
                and row.id != policy.id and named & _replaced_ids(row)]
    later = [row for row in dict.fromkeys([*stored, *unstored]) if row not in db.deleted and row.id not in lineage
             and row.approved_by is not None and row.status in ("active", "retired")]
    if any(policy.id in (other.definition.get("merged_ids") or []) for other in later):
        return set(old_ids), later
    # A version another rule in force replaced (grouped, or a new version of it) is that rule's: it never comes back
    # beside it, whichever was approved first.
    owned = {old_id for other in later if other.status == "active" for old_id in _replaced_ids(other) & set(old_ids)}
    approved = _first_approved(db, actor, [policy.id, *(other.id for other in later)])
    if policy.id not in approved:
        return owned, later
    relevant = [other for other in later if other.id in approved and set(other.definition.get("merged_ids") or []) & set(old_ids)]
    after = {other.id: approved_later(approved[other.id], approved[policy.id]) for other in relevant}
    # Which came first cannot be proven (approvals without a place in the order of writes, stored at the same moment):
    # the retire refuses rather than guess, changing nothing.
    unknown = [other.name for other in relevant if after[other.id] is None]
    require(not unknown, "APPROVAL_ORDER_UNKNOWN", f'Which of "{policy.name}" and '
            f'{", ".join(f"{name!r}" for name in unknown)} was approved first cannot be told, so what retiring it brings '
            "back cannot be decided; retire or restore the versions individually", 409, {"policy_id": policy.id})
    return owned | {old_id for other in relevant if after[other.id]
                    for old_id in other.definition.get("merged_ids") or [] if old_id in old_ids}, later


def _replaced_ids(policy):
    """The versions `policy` replaced: those it grouped and the one it is a new version of."""
    definition = policy.definition or {}
    return set(definition.get("merged_ids") or []) | ({definition["replaces_id"]} if definition.get("replaces_id") else set())


def brought_back_by_retirement(db, actor, policy, related=None, history=None, *, shown=None):
    """The versions `policy` replaced that are in force only because retiring it brought them back, each with the
    retirement it had before (in merged order). Restoring `policy` retires them again with that reason. `related`:
    restore_related's read, and `history` (_history_at) the current and previous history of those in force, when
    already read."""
    old_ids = list(dict.fromkeys(policy.definition.get("merged_ids") or []))
    members = ({row.id: row for row in related if row.id in old_ids} if related is not None
               else _members(db, actor, old_ids))
    active = [row for row in members.values() if row.status == "active"]
    if history is None:
        history = _history_at(db, actor, _restore_history_pairs(active))
    last = {row.id: history.get((row.id, row.revision)) for row in active}
    before = {row.id: history.get((row.id, row.revision - 1)) for row in active}
    # A direct Undo served from an old receipt names the members. Only the stored retirement itself can prove
    # which revisions it returned. Never trust a supplied id, or a member that has since been restored separately.
    recorded = set()
    if shown and any(row and "restored_by" not in row.snapshot for row in last.values()):
        receipt = _retirement_receipts(db, actor, [policy.id]).get((policy.id, policy.revision))
        if receipt and receipt[1].command_kind == "policy.retire":
            recorded = {(row["id"], row["revision"]) for row in receipt[0].get("restored", [])}
    return [(members[old_id], before[old_id]) for old_id in old_ids if old_id in members
            and members[old_id].status == "active" and last[old_id] is not None and before[old_id] is not None
            and (last[old_id].snapshot.get("restored_by") == policy.id or
                 "restored_by" not in last[old_id].snapshot and (old_id, members[old_id].revision) in recorded)
            and before[old_id].snapshot.get("status") == "retired"
            and before[old_id].reason.startswith((MERGED_INTO, CHANGED_INTO))]


def _restore_history_pairs(active):
    return {(row.id, row.revision - back) for row in active for back in (0, 1)}


def restoration_plan(db, actor, policy, shown=None):
    """What restoring `policy` does, or why it is refused: one decision for the restore, its confirmation (GET
    /api/policies/{id}/restoration) and its impact preview. Refused while an active catalogue conversion manages it,
    unless it was in force, when its version is no longer admitted (USE_CATALOGUE_V2), when the state before its
    retirement is unavailable, when its date sets are gone, and when it would apply beside a version it replaced or a
    rule that replaces it, and while personal targets depend on a version it retires again (GOAL_HAS_PERSONAL_TARGETS).
    `shown`: the versions the caller said are retired again (STALE_PREVIEW otherwise). Decided before any vote, in three
    reads (the department's conversion and this rule's binding to it, the related rules, their history) and the personal
    targets' read when it retires versions again. Returns the history row before its retirement and the versions it
    retires again, each with its earlier retirement."""
    from sqlalchemy import exists
    converted, bound = db.execute(select(
        select(m.CatalogueConversion.id).where(m.CatalogueConversion.department_id == actor.department_id,
                                               m.CatalogueConversion.status == 'active').limit(1).scalar_subquery(),
        exists(select(m.RuleSourceBinding.id).join(m.CatalogueConversion,
               m.RuleSourceBinding.migration_proposal_id == m.CatalogueConversion.id).where(
                   m.RuleSourceBinding.source_policy_id == policy.id, m.CatalogueConversion.status == 'active')))).one()
    require(not bound, 'WORKFLOW_STATE', 'This source is managed by an active catalogue conversion; undo the conversion '
            'instead', 409)
    require(policy.status == "retired" and policy.approved_by is not None, "WORKFLOW_STATE",
            "Only a rule that was in force can be restored", 409)
    require_policy_version(db, actor, policy.definition, retained=[policy], converted=converted)
    related = restore_related(db, actor, [policy])
    old_ids = set(policy.definition.get("merged_ids") or [])
    active = [row for row in related if row.id in old_ids and row.status == "active"]
    history = _history_at(db, actor, {(policy.id, policy.revision - 1)} | _restore_history_pairs(active))
    previous = _require_state_before_retirement(db, policy, history.get((policy.id, policy.revision - 1)))
    returning = brought_back_by_retirement(db, actor, policy, related, history, shown=shown)
    leaving = [old for old, _ in returning]
    require_shown(shown, leaving)
    require_restorable([policy], leaving, related)
    if previous.snapshot['active']:
        rule_numbers.require_restore(db, actor, policy, [old.id for old in leaving])
    check_policy_references(db, actor, policy.definition)
    if leaving:
        from .scheduling_facts import guard_goal_change
        guard_goal_change(db, actor, [old.id for old in leaving])
    return previous, returning


def restoration(db, actor, policy):
    """Whether restoring `policy` applies it to rotas again (as approved before its retirement) and the versions it
    retires again, each with its earlier retirement (restoration_plan)."""
    previous, returning = restoration_plan(db, actor, policy)
    return previous.snapshot["active"], returning


def restore_related(db, actor, policies):
    """Read all predecessors and active or proposed replacements in one query, including pending bulk changes."""
    from sqlalchemy import and_, exists, literal
    from apps.api.serialization import json_array_rows
    ids = {policy.id for policy in policies}
    replaced = {ident for policy in policies for ident in _replaced_ids(policy)}
    entries = {entry for policy in policies if (entry := policy.definition.get("calendar_entry_id"))}
    grouped = json_array_rows(db, m.Policy.definition["merged_ids"], "replacing_ids", strings=True)
    replacing = [exists(select(literal(1)).select_from(grouped).where(grouped.c.value.in_(sorted(ids))).correlate(m.Policy)),
                 m.Policy.definition["replaces_id"].as_string().in_(sorted(ids))]
    if entries:
        replacing.append(m.Policy.definition["calendar_entry_id"].as_string().in_(sorted(entries)))
    stored = db.scalars(select(m.Policy).where(
        m.Policy.department_id == actor.department_id, m.Policy.id.not_in(sorted(ids)),
        or_(m.Policy.id.in_(sorted(replaced) or [""]),
            and_(m.Policy.status.in_(("active", "proposed")), or_(*replacing))))).all()
    unstored = [row for row in [*db.new, *db.dirty] if isinstance(row, m.Policy)
                and row.department_id == actor.department_id and row.id not in ids]
    return [row for row in dict.fromkeys([*stored, *unstored]) if row not in db.deleted
            and (row.id in replaced or row.status in ("active", "proposed") and _replaces(row, ids, entries))]


def _replaces(other, ids, entries):
    return bool(ids.intersection(_replaced_ids(other))) or other.definition.get("calendar_entry_id") in entries


def require_restorable(policies, leaving, related):
    """Check the final set together, excluding only the versions leaving in this same transition."""
    replaced = {ident for policy in policies for ident in _replaced_ids(policy)}
    ids = {policy.id for policy in policies}
    entries = set()
    for policy in policies:
        entry = policy.definition.get("calendar_entry_id")
        require(policy.id not in replaced and (not entry or entry not in entries), "WORKFLOW_STATE",
                f"{policy.name} conflicts with another rule being restored", 409)
        if entry:
            entries.add(entry)
    leaving_ids = {row.id for row in leaving}
    for other in related:
        require(other.status != "active" or other.id in leaving_ids or other.id not in replaced,
                "WORKFLOW_STATE", f"{other.name} is already in force; retire it before restoring this rule", 409)
        require(other.status not in ("active", "proposed") or not _replaces(other, ids, entries),
                "WORKFLOW_STATE", f"{other.name} replaces this rule; retire or decline it instead", 409)


def states_before_retirement(db, actor, rows):
    """Each retired version's history row in force just before its retirement (stored, pending or queued by a bulk
    change), by id, in one read; refused when that state is unavailable for any of them."""
    previous = _history_rows(db, actor, rows, back=1)
    for policy in rows:
        _require_state_before_retirement(db, policy, previous.get(policy.id))
    return previous


def _require_state_before_retirement(db, policy, state):
    """`state`, the approved state `policy` had in force before its retirement; refused when it is unavailable."""
    bulk_undo = (db.info.get("bulk") or {}).get("undo_source")
    require(state is not None and state.snapshot.get("status") == "active"
            and isinstance(state.snapshot.get("active"), bool),
            "BULK_UNDO_UNAVAILABLE" if bulk_undo else "WORKFLOW_STATE",
            f'The previous approved rule state is unavailable for "{policy.name}"; ' + (
                "review the rule individually" if bulk_undo else "review its history and propose it again"), 409,
            {"policy_id": policy.id, "policy_name": policy.name})
    return state


def before_retirement(db, actor, policy):
    """The history row of `policy` in force just before its retirement (refused when that state is unavailable)."""
    return states_before_retirement(db, actor, [policy])[policy.id]


def restore_receipt_reply(db, actor, result):
    """Reconstruct the transient retired rows from the direct command's audited input revisions. Replay must
    use those immutable versions in merged order, even after subsequent edits or a writer switch."""
    if "retired" in result or "retirement_reason" not in result:
        return result
    policy = result["record"]
    merged = dict.fromkeys(policy["definition"].get("merged_ids") or [])
    if not merged:
        return {**result, "retired": []}
    audit = db.scalar(select(m.AuditEvent.detail).where(m.AuditEvent.department_id == actor.department_id,
        m.AuditEvent.target_id == policy["id"], m.AuditEvent.action == "policy.restore",
        m.AuditEvent.detail["receipt_id"].as_string() == result["receipt_id"]))
    require(audit and "input_changes" in audit, "BULK_UNDO_UNAVAILABLE",
            "The original restore is missing its change history. Review the rule individually.", 409)
    revisions = {ref["id"]: ref["revision"] for ref in audit["input_changes"]
                 if ref["kind"] == "policies" and ref["id"] in merged}
    history = _history_at(db, actor, set(revisions.items())) if revisions else {}
    require(len(history) == len(revisions) and all(row.snapshot.get("status") == "retired" for row in history.values()),
            "BULK_UNDO_UNAVAILABLE", "The original retired versions are unavailable. Review the rule individually.", 409)
    return {**result, "retired": [{key: history[ident, revisions[ident]].snapshot[key] for key in policy}
                                  for ident in merged if ident in revisions]}


def restore_policy(db, actor, policy, reason, shown=None):
    """Undo a retirement: a rule that was approved and then retired (an ended rule, or retired by mistake) applies
    again as it was approved. Refused for a declined proposal, and for a rule another rule in force replaced
    (retire that rule instead: its undo brings this one back). The versions its retirement brought back are retired
    again in the same step (the Undo of that retirement). `shown`: the versions its confirmation, or the retirement's
    Undo, said are retired again; anything else is refused and changes nothing."""
    if db.info.get("bulk"):
        db.flush()
    # Undo of a retirement: the versions it brought back are retired again in the same step, as they were before (never
    # one at a time, which would bring back what they replaced in turn).
    previous, returning = restoration_plan(db, actor, policy, shown)
    leaving = [old for old, _ in returning]
    active = previous.snapshot["active"]
    # As it was before this retirement, including the retirement that had brought it back (a bulk Undo's redo puts a
    # returned version back this way): restoring that rule's retirement retires it again.
    provenance = {"restored_by": previous.snapshot["restored_by"]} if previous.snapshot.get("restored_by") else None
    last = history_version(db, actor, "policy", policy.id)
    # Retiring them again needs what retiring them needs: as many approvals, and none from the people who proposed them.
    configured = db.get(m.Department, actor.department_id).policy_retire_approvals_required
    approval = transition_approval(db, actor, policy, "restore", reason,
        {"active": active, **({"retiring": sorted([old.id, old.revision] for old in leaving)} if leaving else {})},
        minimum=max((transition_approvals_required(configured, record(old), "retire") for old in leaving), default=1),
        excluded=independence.person_keys(db, [old.created_by for old in leaving if old.created_by]))
    if approval and not approval["complete"]:
        return {"record": record(policy), "impact": [], "restored_ids": [], "approval": approval}
    retired = []
    if returning:
        # One history write for all of them (each retired again with its earlier retirement's reason; restoration_plan
        # checked their personal targets before any vote).
        applying = {old.id for old in leaving if old.active}
        for old in leaving:
            old.status, old.active = "retired", False
        advance_revisions(db, leaving)
        # Who retired each one that applied, as a retire records it: they may not then approve a weaker rule alone.
        signers = {"retirement_approvers": (approval or {}).get("approved_by") or [actor.identity_id]}
        # Retired by this rule again: retiring it again brings them back.
        history_many(db, actor, [("policy", old, retirement.reason, {"retired_by": policy.id, **(
            signers if old.id in applying else {})}) for old, retirement in returning])
        retired = [record(old) for old in leaving]
    if retired:
        # The one active catalogue rule per entry: the retirements are written before this version applies again.
        db.flush()
    policy.status, policy.active = "active", active
    advance_revision(db, policy)
    history(db, actor, "policy", policy, history_reason(f"Restored: {reason}"), snapshot_extra=provenance)
    bump_inputs(db, actor)
    return {"record": record(policy), "impact": [], "restored_ids": [policy.id], "retired": retired,
            "retirement_reason": last.reason if last is not None else reason,
            **({"approval": approval} if approval else {})}


def create_exception(db, actor, value):
    """A proposed exception for one person to one rule (approved separately); its record."""
    require_role(actor, "coordinator")
    from .org_floors import active_rows as active_org_floors
    require(value.policy_id not in {row['id'] for row in active_org_floors(db, actor.organisation_id)},
            'ORG_FLOOR_EXCEPTION', 'Organisation compliance floors cannot have person exceptions', 409)
    row = db.scalar(select(m.Policy).where(m.Policy.id == value.policy_id, m.Policy.department_id == actor.department_id))
    if row is None:
        from . import scheduling_facts
        fact = db.scalar(scheduling_facts.scoped_query(db, actor).where(m.SchedulingFact.id == value.policy_id))
        if fact is not None:
            require(False, "RULE_NOT_ADJUSTABLE",
                    "Personal scheduling facts cannot have exceptions; propose a versioned change on the person's record instead.", 409)
        row = scoped(db, m.Policy, value.policy_id, actor)
    policy = effective_source(db, actor, row)
    person_access(db, actor, value.person_id)
    require(not s.safety_rule(policy['definition']), 'SAFETY_RULE', 'Safety rules cannot have person exceptions', 409)
    require(policy['status'] == "active" and policy['definition']["exception_allowed"],
            "EXCEPTION_NOT_PERMITTED", "This active rule does not permit exceptions", 403)
    require(policy['starts_on'] <= value.starts_on.isoformat() and (policy['ends_on'] is None or value.ends_on.isoformat() <= policy['ends_on']),
            "EXCEPTION_SCOPE", "Exception must be inside the policy's effective dates")
    rule = policy['definition']["rule"]
    if rule["kind"] == "block_quota":
        require(value.starts_on.isoformat() == rule["starts_on"] and value.ends_on.isoformat() == rule["ends_on"],
                "QUOTA_EXCEPTION_WINDOW", "A quota exception must explicitly cover exactly the entire block; partial days cannot waive a block commitment")
    row = m.PolicyException(department_id=actor.department_id, policy_revision=policy['revision'],
                            created_by=actor.identity_id, **value.model_dump())
    db.add(row)
    db.flush()
    history(db, actor, "exception", row, value.reason)
    return record(row)


def exception_approval(db, actor, exception_id):
    """Canonical current load and planning alternatives, never combined across drafts."""
    from packages.domain.rule_map import reach
    from packages.domain.time import local_midnight
    from .schedule import current_publications, in_force_shifts, until

    require_role(actor, 'admin', 'coordinator', 'approver', 'auditor')
    row = scoped(db, m.PolicyException, exception_id, actor)
    person = person_access(db, actor, row.person_id)
    policy = effective_source(db, actor, scoped(db, m.Policy, row.policy_id, actor))
    org = db.get(m.Organisation, actor.organisation_id)
    query = select(m.Workspace).where(shared_clause(), m.Workspace.department_id == actor.department_id,
        m.Workspace.archived_at.is_(None), m.Workspace.status.in_(('draft', 'submitted', 'approved')),
        m.Workspace.starts_on < row.ends_on, m.Workspace.ends_on > row.starts_on)
    if policy['definition'].get('workspace_id'):
        query = query.where(m.Workspace.id == policy['definition']['workspace_id'])
    contexts = [(workspace, None) for workspace in db.scalars(
        query.order_by(m.Workspace.starts_on, m.Workspace.id).limit(101))]
    publications = current_publications(db, [actor.department_id], row.starts_on, row.ends_on, light=True,
        workspace_ids=[policy['definition']['workspace_id']] if policy['definition'].get('workspace_id') else None)
    require(len(contexts) + len(publications) <= 100, 'IMPACT_LIMIT', 'Too many overlapping rotas; review a narrower period', 409)
    published_workspaces = {workspace.id: workspace for workspace in db.scalars(select(m.Workspace).where(shared_clause(),
        m.Workspace.id.in_({publication.workspace_id for publication in publications})))} if publications else {}
    contexts += [(published_workspaces[publication.workspace_id], publication) for publication in publications]
    shared = snapshot_inputs(db, org) if contexts else None
    loads = []
    for workspace, publication in contexts:
        first = max(row.starts_on, publication.starts_on if publication else workspace.starts_on)
        last = min(row.ends_on, until(publication) if publication else workspace.ends_on)
        context = {'workspace_id': workspace.id, 'workspace_name': workspace.name,
                   'status': 'published' if publication else workspace.status,
                   'publication_id': publication.id if publication else None,
                   'starts_on': first.isoformat(), 'ends_on': last.isoformat()}
        if publication and 'shifts' not in publication.snapshot:
            loads.append({**context, 'lines': [], 'complete': False})
            continue
        own = in_force_shifts(publication, publication.snapshot['shifts'], org.timezone) if publication else None
        data = domain_snapshot(db, workspace, shared_inputs=shared, include_fairness=False,
                               current_scheduling=True, own_shifts=own)
        if publication:
            data['workspace'].update(starts_on=row.starts_on.isoformat(), ends_on=row.ends_on.isoformat())
        data['quota_subjects'] = {person.id}
        a, b = local_midnight(first, org.timezone), local_midnight(last, org.timezone)
        found = reach(data, data['policies'], a, b, details=True, policy_id=row.policy_id)['details']
        lines = []
        for line in found.get(row.policy_id, {}).get('lines', []):
            selected = next((p for p in line['people'] if p['person_id'] == person.id), None)
            if selected is not None:
                lines.append({key: line[key] for key in ('line_id', 'line', 'slot', 'kind', 'number')}
                             | {'counts': selected['counts']})
        complete = bool(lines) and all(line['counts'] and all(
            count.get('actual') is not None and count.get('status') != 'unresolved' for count in line['counts']) for line in lines)
        loads.append({**context, 'lines': lines, 'complete': complete})
    return {'exception': record(row), 'policy': policy_versions(db, actor, [policy])[0],
            'person': {'id': person.id, 'display_name': person.display_name},
            'starts_on': row.starts_on.isoformat(), 'ends_on': row.ends_on.isoformat(), 'timezone': org.timezone,
            'current_load': loads, 'complete': bool(loads) and all(load['complete'] for load in loads),
            'basis': 'In-force published duties and each planning rota are counted separately with current rules and required history. '
                     'Count windows retain the rule’s exact dates. Missing counts are unknown; published rotas are unchanged.'}


def policy_exception(db, actor, command):
    if command.kind == "exception.create":
        return {"record": create_exception(db, actor, s.ExceptionInput.model_validate(command.payload))}
    value = s.Decision.model_validate(command.payload)
    row = scoped(db, m.PolicyException, command.target_id, actor)
    expected(row, command.expected_revision)
    if command.kind == "exception.end":
        require(row.status in {"proposed", "approved"}, "WORKFLOW_STATE", "This exception has already ended", 409)
        if row.status == "proposed":
            require_role(actor, "coordinator", "approver")
            require(actor.permits("approver") or person_key(db, row.created_by) == person_key(db, actor.identity_id), "FORBIDDEN",
                    "Only the proposer or an approver can withdraw this exception", 403)
            status = "withdrawn"
        else:
            require_role(actor, "approver")
            status = "ended"
        # Existing exceptions may predate definition history; retain the approved/requested state before ending it.
        if history_version(db, actor, "exception", row.id, row.revision) is None:
            history(db, actor, "exception", row, "Exception retained before ending")
        row.status = status
    elif command.kind == "exception.undo" and row.status == "withdrawn":
        require_role(actor, "coordinator", "approver")
        require(actor.permits("approver") or person_key(db, row.created_by) == person_key(db, actor.identity_id), "FORBIDDEN",
                "Only the proposer or an approver can restore a withdrawn exception request", 403)
        row.status = "proposed"
    else:
        require_role(actor, "approver")
        restoring = command.kind == "exception.undo"
        require(row.status == ("ended" if restoring else "proposed"), "WORKFLOW_STATE",
                "Only an ended exception can be restored" if restoring else "Only a proposed exception can be approved", 409)
        require(not restoring or row.approved_by is not None, "WORKFLOW_STATE",
                "Only a previously approved exception can be restored", 409)
        policy = effective_source(db, actor, scoped(db, m.Policy, row.policy_id, actor))
        require(not s.safety_rule(policy['definition']), 'SAFETY_RULE', 'Safety rules cannot have person exceptions', 409)
        require(policy['status'] == "active" and policy['revision'] == row.policy_revision and policy['definition']["exception_allowed"],
                "STALE_POLICY", "Exception no longer matches an active exception-permitting rule", 409)
        independence.ensure_subject(db, actor, "exception.approve", (row.person_id,), row.created_by,
                            "Exception needs an independent approver", value.reason, row.id)
        row.status = "approved"
        if not restoring:
            row.approved_by = actor.identity_id
    row.revision += 1
    history(db, actor, "exception", row, value.reason)
    bump_inputs(db, actor)
    return {"record": record(row)}




# Similar rules become one rule (packages/domain/rule_groups.py) ----------------------

# Restrictions named like this are suggested as protected time on the academic calendar (a suggestion the person confirms).
from packages.domain.rule_groups import PROTECTED_TIME  # noqa: E402


def grouping_inputs(db, actor):
    """The department's active and proposed rules, the names group names leave out, and the department's first weekday."""
    department = db.get(m.Department, actor.department_id)
    organisation = db.get(m.Organisation, department.organisation_id)
    rows = [record(p) for p in db.scalars(select(m.Policy).where(m.Policy.department_id == actor.department_id,
                                                                  m.Policy.status.in_(["active", "proposed"])))]
    # Catalogue rules are already one rule per idea: grouping reads the older rules only (and leaves alone those a
    # waiting catalogue rule takes over).
    taken = {i for p in rows if p["kind"] == "catalogue" for i in p["definition"].get("merged_ids") or []}
    rows = [p for p in rows if p["kind"] != "catalogue" and p["id"] not in taken]
    named = lambda cls: dict(db.execute(select(cls.id, cls.name).where(cls.department_id == actor.department_id)).all())
    labels = {"people": dict(db.execute(select(m.Person.id, m.Person.display_name).where(m.Person.organisation_id == organisation.id)).all()),
              "programmes": named(m.Programme), "services": named(m.Service)}
    return rows, labels, organisation.week_start


def _calendar_for(payload, entries):
    """Where a protected-time rule sits on the academic calendar: its programme's entry for exactly these dates, or a
    new entry to add (named after the rule). None without one programme or an end date."""
    d = payload["definition"]
    programmes = {d["scope"].get("programme_id")} | {r.get("programme_id") for r in d.get("per_person") or []}
    programmes.discard(None)
    if len(programmes) != 1 or not payload.get("ends_on") or d["rule"]["kind"] != "restriction":
        return None
    programme = programmes.pop()
    same = next((e for e in entries if e.programme_id == programme and e.starts_on.isoformat() == str(payload["starts_on"])
                 and e.ends_on.isoformat() == str(payload["ends_on"])), None)
    from packages.domain.rule_groups import rule_stem
    return {"entry_id": same.id if same else None, "name": same.name if same else rule_stem(payload["name"])[:160], "programme_id": programme,
            "starts_on": str(payload["starts_on"]), "ends_on": str(payload["ends_on"])}


def duplicate_groups(db, actor):
    """Similar rules (the same rule for different people, programmes, sessions or dates) as proposed single rules, and
    protected academic days as protected time on the academic calendar. A preview: nothing is saved here."""
    import re
    from packages.domain.rule_groups import plan, normal, _groupable, rule_stem
    require_role(actor, "coordinator", "admin", "approver")
    rows, labels, week_start = grouping_inputs(db, actor)
    # A rule with a person exception keeps its own id, which the exception names.
    held = set(db.scalars(select(m.PolicyException.policy_id).where(m.PolicyException.department_id == actor.department_id)))
    # Exact copies of another rule are retired (by an approver) rather than grouped: held out of the groups meanwhile.
    from packages.domain.rule_groups import duplicates
    copies = duplicates(rows, held, week_start)
    held |= {c["rule_ids"][0] for c in copies}
    # Advice and the grouping proof need the approved path, including any
    # intermediate versions. Retired rows never enter the candidate pool.
    needed = {i for p in rows if p["kind"] == "allocation_overtime"
              for i in p["definition"]["rule"].get("required_policy_ids") or []}
    retired = []
    if needed:
        from sqlalchemy import false
        from apps.api.snapshots import _snapshot_policy_where
        reachable = _snapshot_policy_where(db, [actor.department_id], false())
        retired = [record(p) for p in db.scalars(select(m.Policy).where(
            m.Policy.department_id == actor.department_id, m.Policy.status == "retired",
            or_(m.Policy.id.in_(needed), reachable)))]
    groups = plan(rows + retired, labels, week_start, held)
    entries = list(db.scalars(select(m.ProgrammeCalendarEntry).where(m.ProgrammeCalendarEntry.department_id == actor.department_id)))
    protected = re.compile(PROTECTED_TIME, re.I)
    for g in groups:
        if "payload" in g and protected.search(g["name"]):
            g["calendar"] = _calendar_for(g["payload"], entries)
    grouped = {i for g in groups if "payload" in g for i in g["rule_ids"]}
    waiting = {i for p in rows if p["status"] == "proposed" for i in p["definition"].get("merged_ids") or []}
    for p in rows:
        if p["id"] in grouped or p["kind"] != "restriction" or not protected.search(p["name"]) or not _groupable(p, waiting):
            continue
        payload = {"name": rule_stem(p["name"])[:160], "owner": p["owner"], "source": "Protected time on the academic calendar", "active": True,
                   "starts_on": p["starts_on"], "ends_on": p["ends_on"], "definition": {**normal(p["definition"]), "merged_ids": [p["id"]]}}
        calendar = _calendar_for(payload, entries)
        if calendar:
            groups.append({"shape": "protect", "rule_ids": [p["id"]], "kind": p["kind"], "name": p["name"], "lines": 0, "people": 0,
                           "amounts": None, "default_amount": None, "starts_on": payload["starts_on"], "ends_on": payload["ends_on"],
                           "switched_off": False, "payload": payload, "calendar": calendar})
    active = sum(p["status"] == "active" for p in rows)
    merged = sum(len(g["rule_ids"]) for g in groups if "payload" in g and g["shape"] != "protect")
    made = sum(1 for g in groups if "payload" in g and g["shape"] != "protect")
    # Changes that are not identical, each its own choice with what changes: balances as Balance goals, and overtime
    # offers switched off by retired limits pointed at the limits in force.
    from packages.domain.rule_groups import goal_conversions, overtime_switch_on
    services = {c.id: {"mode": c.mode} for c in db.scalars(select(m.Service).where(m.Service.department_id == actor.department_id))}
    changes = [c for c in goal_conversions(rows, services) + overtime_switch_on(rows + retired, week_start)
               if not set(c["rule_ids"]) & grouped and not (c["shape"] == "overtime" and c["missing"])]
    if not grouped:
        # Phase 3, once phases 1 and 2 are in force: tables whose lines have their own settings, and ended rules.
        from packages.domain.rule_groups import simplify
        rotas = [(first, last) for first, last in db.execute(select(m.Workspace.starts_on, m.Workspace.ends_on).where(
            shared_clause(), m.Workspace.department_id == actor.department_id, m.Workspace.archived_at.is_(None)))]
        more, also = simplify(rows, labels, week_start, held, today=independence.today(db, actor.department_id), rotas=rotas, services=services)
        taken = {i for c in more + also for i in c["rule_ids"]}
        changes = [c for c in changes if not set(c["rule_ids"]) & taken] + also
        groups += more
        merged += sum(len(g["rule_ids"]) for g in more)
        made += len(more)
    retiring = {c["rule_ids"][0] for c in copies}
    changes = [c for c in changes if not set(c["rule_ids"]) & retiring] + copies
    return {"groups": groups, "changes": changes, "rules": merged, "active": active, "after": active - merged + made}


def grouping_proof(db, actor, groups, model=False, score_may_move=False):
    """What the proposed groups would change, per rota being planned: validator findings and quota rows (rule ids
    mapped to the new rules), the schedule score, the rules the scheduler reads and, with `model`, the CP-SAT model
    itself. Empty differences prove the grouping changes nothing."""
    from packages.domain.rule_groups import canonical_model, expanded, same_checks, same_model
    from packages.domain.score import schedule_score
    department = db.get(m.Department, actor.department_id)
    week_start = db.get(m.Organisation, department.organisation_id).week_start
    # A change may add a second rule (`extra`: a Balance goal) or only retire (`retire`: an ended rule).
    groups = [g for g in groups if "payload" in g or g.get("retire")]
    id_map = {i: f"00000000-0000-4000-8000-{n:012d}" for n, g in enumerate(groups) for i in g["rule_ids"]}
    made = [{**payload, "id": f"00000000-0000-4000-{k:04d}-{n:012d}", "status": "active", "active": True, "revision": 1,
             "kind": payload["definition"]["rule"]["kind"], "department_id": actor.department_id}
            for n, g in enumerate(groups) for k, payload in enumerate(([g["payload"]] if "payload" in g else []) + g.get("extra", []), 8000)]
    retire = [{**record(p), "status": "retired", "active": False}
              for p in db.scalars(select(m.Policy).where(m.Policy.id.in_(list(id_map) or [""])))]
    workspaces = list(db.scalars(select(m.Workspace).where(shared_clause(), m.Workspace.department_id == actor.department_id,
                                 m.Workspace.status.in_(["draft", "submitted", "approved"]), m.Workspace.archived_at.is_(None))))
    require(len(workspaces) <= 100, "IMPACT_LIMIT", "Too many current rotas for an interactive proof")
    from .accounting_calendars import visible as visible_accounting_calendars
    calendars = {row.id: record(row) for row in db.scalars(visible_accounting_calendars(
        department.organisation_id, actor.department_id))}
    rules = [record(p) for p in db.scalars(select(m.Policy).where(m.Policy.department_id == actor.department_id, m.Policy.status == "active"))]
    after = [p for p in rules if p["id"] not in id_map] + made
    result = {"rules_before": len(rules), "rules_after": len(after),
              "solver_inputs_equal": expanded(rules, id_map, week_start, accounting_calendars=calendars, organisation_id=department.organisation_id)
              == expanded(after, None, week_start, accounting_calendars=calendars, organisation_id=department.organisation_id), "rotas": []}
    for w in workspaces:
        before_data = domain_snapshot(db, w, operational=w.status == "published", mandatory_rules=False)
        after_data = domain_snapshot(db, w, operational=w.status == "published", policy_overrides=retire + made,
                                     mandatory_rules=False)
        a, b = evaluate({**before_data, '_skip_rounds': True}), evaluate({**after_data, '_skip_rounds': True})
        diff = same_checks(a, b, id_map)
        score = lambda data, validation: schedule_score(data, validation, data["department"].get("generation_defaults"))["score"]
        result["rotas"].append({"workspace_id": w.id, "name": w.name, "status": w.status, **diff,
                                "findings": len(a["findings"]), "findings_after": len(b["findings"]), "quota_rows": len((a.get("quota_report") or {}).get("rows", [])),
                                "solver_inputs_equal": expanded(
                                    before_data["policies"], id_map, week_start,
                                    accounting_calendars=before_data.get("accounting_calendars"),
                                    organisation_id=before_data["organisation"]["id"])
                                == expanded(
                                    after_data["policies"], None, week_start,
                                    accounting_calendars=after_data.get("accounting_calendars"),
                                    organisation_id=after_data["organisation"]["id"]),
                                "score_before": score(before_data, a), "score_after": score(after_data, b)})
        if model:
            result["rotas"][-1]["model_equal"] = same_model(canonical_model(before_data), canonical_model(after_data), id_map)
    result["identical"] = result["solver_inputs_equal"] and all(
        not r["findings_only_before"] and not r["findings_only_after"] and r["quota_equal"] and r["solver_inputs_equal"]
        and (score_may_move or r["score_before"] == r["score_after"]) and r.get("model_equal", True) for r in result["rotas"])
    return result


# Retirement reasons that an undo recognises: an ended rule, and a clinic permission opened (until changed).
ENDED_REASON = s.ENDED_REASON
OPENED_REASON = "Until changed (was until {}):"
CHANGE_SOURCES = {"goal": "Converted to a Balance goal", "overtime": "Overtime switched back on with the limits in force",
                  "companions": "Joined; an implied line dropped", "order": "Joined into the allocation order; balancing as a Balance goal",
                  "ceiling": "Joined into the weekly ceiling"}


def group_rules(db, actor, command):
    """Propose one rule per previewed group (and protected time for academic days). The old rules keep applying until
    an independent approver activates the new rule (which retires them); retiring it later brings them back."""
    from types import SimpleNamespace
    from .catalogue import write_catalogue
    require_role(actor, "coordinator", "admin")
    value = s.PolicyGroupInput.model_validate(command.payload)
    preview = duplicate_groups(db, actor)
    found = {frozenset(g["rule_ids"]): g for g in preview["groups"] if "payload" in g}
    created, calendar = [], 0
    for ids in value.changes:
        change = next((c for c in preview["changes"] if frozenset(c["rule_ids"]) == frozenset(ids)), None)
        require(change is not None, "GROUP_CHANGED", "This change no longer applies the same way; preview again", 409)
        # An ended rule is retired by an approver (Retire, or the script's --activate --changes), not proposed.
        require(not change.get("retire"), "WORKFLOW_STATE", "An ended or duplicate rule is retired by an approver, not proposed", 422)
        what = CHANGE_SOURCES.get(change["shape"], "Rule simplification")
        for payload in [change["payload"], *change.get("extra", [])]:
            payload = {**payload, "source": f"{what}: {value.reason}"[:500]}
            created.append(create_policy(db, actor, SimpleNamespace(payload=payload))["record"])
    for ids in value.groups:
        group = found.get(frozenset(ids))
        require(group is not None, "GROUP_CHANGED", "These rules no longer group the same way; preview the groups again", 409)
        rename = next((value.names[i] for i in ids if i in value.names), None)
        if rename:
            group = {**group, "payload": {**group["payload"], "name": rename}}
        link = value.link_calendar and group.get("calendar")
        require(group["shape"] != "protect" or link, "GROUP_NOTHING", "This rule is only linked to the academic calendar; keep that option on")
        what = "Linked to the academic calendar" if group["shape"] == "protect" else f"Grouped from {len(ids)} similar rules"
        payload = {**group["payload"], "source": f"{what}: {value.reason}"[:500]}
        if link:
            entry = link["entry_id"]
            if not entry:
                entry = write_catalogue(db, actor, SimpleNamespace(target_id=None, expected_revision=None, payload={
                    "catalogue": "programme_calendar_entries", "reason": value.reason,
                    "value": {"programme_id": link["programme_id"], "name": link["name"], "kind": "academic_block",
                              "description": "Protected time (added when grouping rules)", "starts_on": link["starts_on"], "ends_on": link["ends_on"]}}))["record"]["id"]
                calendar += 1
            payload["definition"] = {**payload["definition"], "calendar_entry_id": entry}
        created.append(create_policy(db, actor, SimpleNamespace(payload=payload))["record"])
    rules = sum(len(ids) for ids in value.groups + value.changes)
    return {"records": created, "calendar_entries": calendar,
            "message": f"{len(created)} rule{'s' if len(created) != 1 else ''} proposed in place of {rules}. "
                       "The old rules keep applying until an approver activates each new one; retiring it brings them back."}
