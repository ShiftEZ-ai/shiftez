"""Recorded candidate facts and necessary quota bounds for a planning period."""
from collections import OrderedDict
from copy import deepcopy
from datetime import date, timedelta
from functools import cache
from threading import Lock
from zoneinfo import ZoneInfo
from sqlalchemy import bindparam, exists, func, literal, select, true

from apps.api import models as m
from apps.api.auth import require_role
from apps.api.errors import Problem, require
from apps.api.snapshots import (_in_write_transaction, context_draft_hint, domain_snapshot, draft_policy_hint,
                                generation_role_bindings, remember_baseline_hint, snapshot_hash)
from packages.contracts import schemas as s
from packages.domain.candidate_evidence import candidate_evidence, placement_exclusions
from packages.domain.finding_causes import quota_shortfalls
from packages.domain.generation_scope import has_population, population_allows, selected_session_ids
from packages.domain.input_manifest import digest
from packages.domain.recurrence import inactive
from packages.domain.rota_summary import normalized_check, requirement_references
from packages.domain.time import aware, local_midnight
from packages.domain.validation import (failure_class_for, prepare_assignment_trials,
                                        qualification_evidence_state,
                                        qualification_record_state,
                                        record_completeness_issues)
from .common import scoped
from .conditional_reads import row_revision_stamp
from .planner_tools import PLANNER_ROLES
from .rota_summary import reusable_check
from .staffing import MAX_DIRECTORY_MATCHES, MAX_SCOPE_SHIFTS, _engine_refs, _lru_get, _lru_set
from .workspace_access import require_read


_READINESS_CACHE: OrderedDict[tuple, tuple[str, dict]] = OrderedDict()
_READINESS_CACHE_LOCK = Lock()
_READINESS_CACHE_LIMIT = 64


@cache
def _readiness_stamp_query(dialect_name, include_roles):
    """Cache only the statement structure. Bind the authorised scope on every read."""
    from apps.api.workspace_baselines import _latest_ordering
    from .events import recurring_blockers
    from .workspace_reads import _row_stamp_value_for_dialect, stored_check_stamp

    workspace_id, department_id, organisation_id = (
        bindparam('workspace_id'), bindparam('department_id'), bindparam('organisation_id'))
    D, Org, B, W, P = m.Department, m.Organisation, m.WorkspaceBaseline, m.Workspace, m.Publication
    shifts = select(func.count()).select_from(m.Shift).where(m.Shift.workspace_id == workspace_id)
    people = select(func.count()).select_from(m.Person).where(m.Person.organisation_id == organisation_id)
    baseline = (
        select(B.id.label('baseline_id'), B.payload_hash.label('baseline_hash'))
        .where(B.workspace_id == workspace_id).order_by(*_latest_ordering()).limit(1).subquery()
    )
    blockers = exists(recurring_blockers(organisation_id).with_only_columns(literal(1)))

    def revisions(model, *fields):
        return select(model.id, _row_stamp_value_for_dialect(dialect_name, model.revision, *fields))

    def stamp(query):
        return row_revision_stamp(None, query, dialect_name=dialect_name)

    columns = [
        shifts.scalar_subquery().label('shift_count'), people.scalar_subquery().label('people_count'),
        stored_check_stamp(workspace_id).label('validation_stamp'), W.validation.is_(None).label('validation_is_null'),
        D.revision, D.catalogue_revision, D.generation_defaults, D.display_settings,
        D.operating_calendar_id, D.weekend_days,
        Org.revision, Org.input_revision, Org.availability_revision, Org.timezone, Org.week_start,
        baseline.c.baseline_id, baseline.c.baseline_hash, blockers.label('has_blockers'),
        stamp(revisions(D, D.catalogue_revision).where(D.organisation_id == organisation_id)),
        stamp(revisions(P, P.created_at, P.effective_until).where(P.department_id == department_id)),
        stamp(revisions(W, W.content_revision).where(W.department_id == department_id)),
    ]
    if include_roles:
        # Population scopes can read role links even without a policy that bumps availability_revision.
        R, identity = m.RoleBinding, m.Identity
        roles = revisions(R, R.identity_id, R.revoked, R.role, R.starts_on, R.ends_on,
                          identity.revision, identity.disabled, identity.person_id)
        columns.append(stamp(roles.select_from(R).outerjoin(identity, identity.id == R.identity_id)
                             .where(R.department_id == department_id)))
    return (select(*columns).select_from(W).join(D, D.id == W.department_id)
            .join(Org, Org.id == D.organisation_id).outerjoin(baseline, true())
            .where(W.id == workspace_id, D.id == department_id, Org.id == organisation_id))


def _readiness_stamp(db, actor, workspace, scope):
    from .workspace_reads import _remember_no_recurring_blockers, check_stamp, fingerprint_environment

    include_roles = scope is not None and 'roles' in scope.conditions.fields()
    stmt = _readiness_stamp_query(db.get_bind().dialect.name, include_roles)
    row = db.execute(stmt, {
        'workspace_id': workspace.id, 'department_id': actor.department_id,
        'organisation_id': actor.organisation_id,
    }).mappings().one()
    _check_limits(row['shift_count'], row['people_count'])
    remember_baseline_hint(db, workspace, row['baseline_id'], row['baseline_hash'])
    _remember_no_recurring_blockers(db, actor.organisation_id, row['has_blockers'])
    # A completed check and recurring event expiry can change without a workspace revision.
    validation = row['validation_stamp']
    if validation is None and not row['validation_is_null']:
        validation = check_stamp(db, workspace)
    return digest([
        *row.values(), validation, fingerprint_environment(db, actor, workspace),
        workspace.revision, workspace.content_revision, workspace.status,
        workspace.starts_on, workspace.ends_on, workspace.origin,
        workspace.base_publication_id, workspace.replaces_publication_id, workspace.context_draft_id,
        workspace.rule_adjustments, workspace.target_overrides, workspace.input_entries,
        draft_policy_hint(workspace), context_draft_hint(db, workspace),
        m.now().astimezone(ZoneInfo(row['timezone'])).date(),
    ])


def _check_limits(count, people_count):
    require(count <= MAX_SCOPE_SHIFTS, 'STAFFING_SCOPE_LIMIT', 'Narrow the planning period to inspect recorded facts.', 409)
    require(people_count <= MAX_DIRECTORY_MATCHES, 'STAFFING_DIRECTORY_LIMIT',
            'The recorded directory exceeds the supported context size; no complete readiness claim is available.', 409)


def _require_current(current, value):
    require(current == value.expected_fingerprint, 'STALE_INPUTS', 'Planning inputs changed; reload the rota.', 409)


def context(db, actor, workspace_id, value):
    require_role(actor, *PLANNER_ROLES)
    workspace = scoped(db, m.Workspace, workspace_id, actor)
    count = db.scalar(select(func.count()).select_from(m.Shift).where(m.Shift.workspace_id == workspace.id))
    people_count = db.scalar(select(func.count()).select_from(m.Person).where(m.Person.organisation_id == actor.organisation_id))
    _check_limits(count, people_count)
    return workspace, *_context(db, actor, workspace, value)


def _context(db, actor, workspace, value):
    source = domain_snapshot(db, workspace, include_manifest_sources=False)
    current = source['fingerprint']
    _require_current(current, value)
    if value.generation_scope is not None:
        from .policies import condition_references
        try:
            condition_references(db, actor, value.generation_scope.conditions)
        except Problem as error:
            raise Problem(422, 'INVALID_SCOPE', 'Choose a population from this department.') from error
    require(len(source['shifts']) <= MAX_SCOPE_SHIFTS * 2, 'STAFFING_SCOPE_LIMIT', 'Narrow the planning period to inspect recorded facts.', 409)
    require(set(value.session_ids) <= set(source['focus_ids']), 'INVALID_SCOPE', 'Choose sessions from this rota.')
    source['generation_session_ids'] = value.session_ids or source['focus_ids']
    if value.generation_scope is not None:
        source['generation_scope'] = value.generation_scope.model_dump(mode='json')
        if 'roles' in value.generation_scope.conditions.fields():
            source['generation_role_bindings'] = generation_role_bindings(db, workspace)
        require(has_population(source), 'INVALID_SCOPE', 'No people match over the selected duty intervals.')
    source = prepare_assignment_trials(source)
    selected = set(selected_session_ids(source))
    shifts = [shift for shift in source['shifts'] if shift['id'] in selected and not inactive(shift)]
    checked = reusable_check(workspace.validation, current, source['department'].get('generation_defaults'))
    checked = checked and {row['shift_id'] for row in workspace.validation['coverage']} == set(source['focus_ids'])
    result = {'workspace_id': workspace.id, 'fingerprint': current,
        'context_fingerprint': snapshot_hash([current, sorted(selected), source.get('generation_scope')]),
        'scope_window': {'start': workspace.starts_on, 'end': workspace.ends_on},
        'generation_scope': source.get('generation_scope'), 'session_ids': sorted(selected), 'sessions': len(shifts),
        'checked_at': workspace.validation['evaluated_at'] if checked else None, 'checked': bool(checked),
        'complete': False, 'basis': 'known_records_not_solver_proof', 'records_coverage': 'assigned_people_only',
        'groups': [], 'check_action': 'workspace.validate'}
    return source, shifts, result


def candidate(source, shift, person_id, *, definition=None, population_allowed=None):
    """Return one candidate's recorded evidence using request-local shared facts.

    Readiness inspects the same duty for many people.  The effective duty
    definition and population predicate are invariant across those people, so
    callers can provide their already-computed values and avoid repeating the
    resolver and scope walk for every participant.
    """
    row = candidate_evidence(source, person_id, shift, definition=definition)
    retained = any(p['person_id'] == person_id for p in shift['participants'])
    reasons = placement_exclusions(row, retained=retained)
    if not retained:
        if population_allowed is None:
            population_allowed = population_allows(source, shift, person_id)
        if not population_allowed:
            reasons.append({'code': 'OUTSIDE_GENERATION_POPULATION'})
    return {'person_id': person_id, 'start': shift['start'], 'end': shift['end'],
            'retained': retained, 'exclusions': reasons}


_REMEDIATION_META = {
    'MEMBERSHIP_MISSING': (s.PERMISSIONS['membership.create'], 'People › Department memberships'),
    'RANK_NOT_ALLOWED': (s.PERMISSIONS['membership.create'], 'People › Department memberships'),
    'PERSON_INACTIVE': (s.PERMISSIONS['membership.create'], 'People › Active status'),
    'ELIGIBILITY_MISSING': (s.PERMISSIONS['eligibility.create'], 'People › Clinic eligibilities'),
    'ELIGIBILITY_ENDED': (s.PERMISSIONS['eligibility.create'], 'People › Clinic eligibilities'),
    'PROGRAMME_MISSING': (s.PERMISSIONS['catalogue.programmes'], 'People › Programme memberships'),
    'CAPABILITY_NOT_GRANTED': (s.PERMISSIONS['grant.create'], 'People › Skills & grants'),
    'EXTERNAL_ROTATION': (s.PERMISSIONS['rotation.plan'], 'People › Rotations'),
    'UNAVAILABLE': (s.PERMISSIONS['availability.update'], 'People › Leave & availability'),
    'RESTRICTION': (s.PERMISSIONS['rule.propose'], 'Rules'),
}


def _remediation_meta(code):
    roles, path = _REMEDIATION_META.get(code, ((), None))
    return list(roles), path


def readiness(db, actor, workspace_id, value):
    if _in_write_transaction(db):
        _, source, shifts, result = context(db, actor, workspace_id, value)
        return _evaluate_readiness(source, shifts, result)

    workspace = require_read(db, actor, workspace_id)
    scope = value.generation_scope
    stamp = _readiness_stamp(db, actor, workspace, scope)
    key = (*_engine_refs(db), actor.organisation_id, actor.department_id, workspace.id,
           actor.identity_id, tuple(sorted(actor.roles)), tuple(sorted(set(value.session_ids))),
           scope.model_dump_json() if scope is not None else None)
    with _READINESS_CACHE_LOCK:
        hit = _lru_get(_READINESS_CACHE, key)
    if hit is not None and hit[0] == stamp:
        _require_current(hit[1]['fingerprint'], value)
        return deepcopy(hit[1])

    result = _evaluate_readiness(*_context(db, actor, workspace, value))
    stored = deepcopy(result)
    with _READINESS_CACHE_LOCK:
        for old in list(_READINESS_CACHE):
            if old[0]() is None or old[1]() is None:
                del _READINESS_CACHE[old]
        _lru_set(_READINESS_CACHE, key, (stamp, stored), _READINESS_CACHE_LIMIT)
    return result


def _evaluate_readiness(source, shifts, result):
    # Candidate evidence is immutable for this request.  Installing the
    # canonical cache lets the readiness pass and the completeness pass share
    # qualification, absence, and restriction answers without changing the
    # caller's snapshot or the domain semantics.
    source = {**source,
              '_candidate_evidence_policy_source': source.get('policies'),
              '_candidate_evidence_cache': {},
              '_qualification_evidence_cache': source.get('_qualification_evidence_cache') or {},
              '_qualification_failures_cache': source.get('_qualification_failures_cache') or {},
              '_candidate_absence_cache': source.get('_candidate_absence_cache') or {}}
    population_cache = {}
    definition_cache = {}

    def duty_definition(shift):
        key = shift['id']
        if key not in definition_cache:
            from packages.domain.validation import effective_type_definition
            definition_cache[key] = effective_type_definition(source, shift)
        return definition_cache[key]

    def population_allowed(shift, person_id):
        key = (shift['id'], person_id)
        if key not in population_cache:
            population_cache[key] = population_allows(source, shift, person_id)
        return population_cache[key]

    groups, states, effective_states = {}, {}, {}
    for shift in shifts:
        participants = {p['person_id'] for p in shift['participants']}
        if not participants:
            continue
        definition = duty_definition(shift)
        for pid in participants:
            for reason in candidate(source, shift, pid, definition=definition)['exclusions']:
                key = (reason['code'], reason.get('service_id'), reason.get('rule_id'),
                       shift['assignment_type_id'], shift['start'], shift['end'])
                groups.setdefault(key, set()).add(pid)
                effective = qualification_record_state(source, pid, shift, reason)
                if effective is not None:
                    effective_states.setdefault(key, []).append(effective)
                # As for the candidate pool: one person with nothing recorded is enough to ask for the record.
                if states.get(key) != 'unknown':
                    states[key] = qualification_evidence_state(source, pid, shift, reason)
    result['groups'] = []
    for key, ids in groups.items():
        code, service, rule, typ, start, end = key
        owner_roles, remediation_path = _remediation_meta(code)
        row = {
            'code': code, 'service_id': service, 'rule_id': rule, 'assignment_type_id': typ,
            'start': start, 'end': end, 'people': len(ids),
            'sample_person_ids': sorted(ids)[:s.AUTOSCHEDULE_PRECHECK_LIMITS['samples']],
            'failure_class': failure_class_for(code),
            **({'evidence_state': states[key]} if states[key] else {}),
            'owner_roles': owner_roles,
            'remediation_path': remediation_path,
        }
        state_rows = effective_states.get(key, [])
        if state_rows and len({item['state'] for item in state_rows}) == 1:
            row['effective_state'] = state_rows[0]['state']
            if len({item['reason'] for item in state_rows}) == 1:
                row['effective_reason'] = state_rows[0]['reason']
            if len({(item['interval'] is None, tuple(sorted((item['interval'] or {}).items())))
                    for item in state_rows}) == 1:
                row['effective_interval'] = state_rows[0]['interval']
        result['groups'].append(row)
    has_scope_filter = source.get('generation_scope') is not None or source.get('planning_population') is not None
    result['candidate_pool_issues'] = record_completeness_issues(
        source, shifts,
        population_filter=population_allowed if has_scope_filter else None)
    result['candidate_pool_scanned'] = True
    result['shortfalls'] = quota_shortfalls(source)
    counts = {'data': 0, 'configuration': 0, 'code': 0}
    for row in (*result['groups'], *result['candidate_pool_issues'], *result['shortfalls']):
        fc = row.get('failure_class') or failure_class_for(row.get('code'))
        if fc in counts:
            counts[fc] += 1
    result['failure_classes'] = {k: v for k, v in counts.items() if v}
    result['failure_class'] = ('code' if counts['code'] else 'data' if counts['data']
                               else 'configuration' if counts['configuration'] else None)
    return result


def exclusion(source, actor, shift, person_id, reason):
    """Related same-department dated records only; private absences supply no identity or reason."""
    code, state = reason['code'], qualification_evidence_state(source, person_id, shift, reason)
    effective = qualification_record_state(source, person_id, shift, reason)
    collection = {'MEMBERSHIP_MISSING': 'memberships', 'RANK_NOT_ALLOWED': 'memberships',
        'ELIGIBILITY_MISSING': 'eligibilities', 'CAPABILITY_NOT_GRANTED': 'grants',
        'EXTERNAL_ROTATION': 'rotations', 'PROGRAMME_MISSING': 'programme_memberships'}.get(code)
    rows = source['_person_rows'].get(collection, {}).get(person_id, ()) if collection else ()
    rows = [row for row in rows if row.get('department_id') == actor.department_id
        and (not reason.get('service_id') or row.get('service_id') == reason['service_id'])
        and (not reason.get('capability_id') or row.get('capability_id') == reason['capability_id'])
        and (not reason.get('programme_ids') or row.get('programme_id') in reason['programme_ids'])]
    if code == 'ELIGIBILITY_MISSING' and rows and all(row.get('ends_on') and
            local_midnight(date.fromisoformat(row['ends_on']), source['organisation']['timezone'])
            <= aware(shift['start']) for row in rows):
        code = 'ELIGIBILITY_ENDED'
    refs = [{'collection': collection, **{key: row[key] for key in s.PlanningRecordReference.model_fields
                                         if key != 'collection' and key in row}} for row in rows]
    action = {'ELIGIBILITY_MISSING': ('open_eligibility', 'eligibility.create'),
              'ELIGIBILITY_ENDED': ('open_eligibility', 'eligibility.create'),
              'PROGRAMME_MISSING': ('open_programmes', 'catalogue.programmes'),
              'UNAVAILABLE': ('open_leave', 'availability.update'),
              'RESTRICTION': ('review_assignments', 'rule.propose')}.get(code)
    roles, remediation_path = _remediation_meta(code)
    if action:
        roles = list(s.PERMISSIONS[action[1]])
    hints = []
    if action and actor.permits(*roles):
        zone = ZoneInfo(source['organisation']['timezone'])
        hints = [{'action': action[0], 'prefill': {
            'starts_on': aware(shift['start']).astimezone(zone).date().isoformat(),
            'ends_on': ((aware(shift['end']).astimezone(zone) - timedelta(microseconds=1)).date() + timedelta(days=1)).isoformat(),
            'person_id': person_id, 'shift_ids': [shift['id']], 'rule_id': reason.get('rule_id'),
            'service_ids': [reason['service_id']] if reason.get('service_id') else shift['service_ids'],
            'assignment_type_ids': [shift['assignment_type_id']],
            **({'programme_ids': list(reason['programme_ids'])} if reason.get('programme_ids') else {})}}]
    return {'code': code, 'failure_class': failure_class_for(code), **({'evidence_state': state} if state else {}),
            **({'effective_state': effective['state'],
                'effective_reason': effective['reason'],
                'effective_interval': effective['interval']} if effective else {}),
            **{key: reason[key] for key in ('service_id', 'rule_id', 'capability_id', 'allowed_category_ids', 'programme_ids') if key in reason},
            'related_records': refs, 'owner_roles': list(roles), 'remediation_path': remediation_path, 'fix_hints': hints}


def evidence(db, actor, workspace_id, observation_id, value):
    workspace, source, shifts, result = context(db, actor, workspace_id, value)
    require(result['checked'], 'CHECK_REQUIRED', 'Run the current rota check before inspecting this requirement.', 409)
    check = normalized_check(workspace.validation)
    _, observations, _ = requirement_references(check['findings'], set())
    observation = next((o for o in observations if o['id'] == observation_id), None)
    require(observation is not None, 'NOT_FOUND', 'Requirement not found in this rota check.', 404)
    shift = next((row for row in shifts if row['id'] == observation['shift_id']), None)
    require(shift is not None, 'INVALID_SCOPE', 'Select the duty named by this requirement.')
    # Duty qualification is not a scoped/pooled rule proof; keep the requirement and interval explicit.
    people = sorted({r['person_id'] for r in source['memberships'] if r['department_id'] == actor.department_id}
                    & source['people'].keys())
    rows = []
    for pid in people[value.offset:value.offset + value.limit]:
        row = candidate(source, shift, pid)
        rows.append({**row, 'exclusions': [exclusion(source, actor, shift, pid, r) for r in row['exclusions']]})
    primary = next((f for f in check['findings'] if requirement_references([f], set())[1][0]['id'] == observation_id), None)
    hints = (primary or {}).get('fix_hints', []) if actor.permits('coordinator') else []
    return {**result, 'records_coverage': 'paged_duty_candidates', 'observation': observation,
        'candidates': rows, 'total': len(people), 'offset': value.offset, 'limit': value.limit,
        'has_more': value.offset + len(rows) < len(people), 'requirement_scope_complete': False, 'fix_hints': hints}
