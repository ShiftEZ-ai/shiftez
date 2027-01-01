"""Recorded candidate facts and necessary quota bounds for a planning period."""
from collections import OrderedDict
from copy import deepcopy
from datetime import date, timedelta
from functools import cache
import json
from threading import Lock
from weakref import ref
from zoneinfo import ZoneInfo
from sqlalchemy import bindparam, exists, func, literal, select, true
from sqlalchemy.orm import aliased, defer

from apps.api import models as m
from apps.api.auth import require_role
from apps.api.errors import Problem, require
from apps.api.snapshots import (context_draft_hint, current_toolchain_digest, domain_snapshot, draft_policy_hint,
                                fingerprint, generation_role_bindings, remember_baseline_hint, snapshot_hash)
from packages.contracts import schemas as s
from packages.domain.candidate_evidence import candidate_evidence, placement_exclusions
from packages.domain.finding_causes import quota_shortfalls
from packages.domain.generation_scope import has_population, population_allows, selected_session_ids
from packages.domain.input_manifest import advice_cache_hint, digest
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
from .read_projections import FINGERPRINT_VERSION
from .rota_summary import reusable_check
from .staffing import MAX_DIRECTORY_MATCHES, MAX_SCOPE_SHIFTS


_READINESS_CACHE: OrderedDict[tuple, tuple[str, dict]] = OrderedDict()
_READINESS_CACHE_LOCK = Lock()
_READINESS_CACHE_LIMIT = 64
_READINESS_CACHE_VERSION = 1
_REAL_DOMAIN_SNAPSHOT = domain_snapshot
_REAL_CANDIDATE_EVIDENCE = candidate_evidence
_REAL_POPULATION_ALLOWS = population_allows
_REAL_RECORD_COMPLETENESS = record_completeness_issues
_REAL_QUOTA_SHORTFALLS = quota_shortfalls


def _readiness_cache_eligible(db):
    if (db.connection().info.get('rota_write') or db.new or db.dirty or db.deleted
            or db.info.get('_snapshot_input_revisions')):
        return False
    return (domain_snapshot is _REAL_DOMAIN_SNAPSHOT
            and candidate_evidence is _REAL_CANDIDATE_EVIDENCE
            and population_allows is _REAL_POPULATION_ALLOWS
            and record_completeness_issues is _REAL_RECORD_COMPLETENESS
            and quota_shortfalls is _REAL_QUOTA_SHORTFALLS)


@cache
def _readiness_stamp_query(dialect_name, include_roles):
    """Static readiness revision-stamp query; built once per dialect so hot reads only bind parameters."""
    from apps.api.workspace_baselines import _latest_ordering
    from .events import recurring_blockers
    from .workspace_reads import _row_stamp_value_for_dialect, stored_check_stamp

    workspace_id, department_id, organisation_id = (
        bindparam('workspace_id'), bindparam('department_id'), bindparam('organisation_id'))
    D, Org, B, W = m.Department, m.Organisation, m.WorkspaceBaseline, m.Workspace
    D2, P, W2 = aliased(m.Department), m.Publication, aliased(m.Workspace)
    shift_count_sq = select(func.count()).select_from(m.Shift).where(m.Shift.workspace_id == workspace_id).scalar_subquery()
    people_count_sq = select(func.count()).select_from(m.Person).where(
        m.Person.organisation_id == organisation_id).scalar_subquery()
    latest_baseline = (
        select(B.id.label('baseline_id'), B.payload_hash.label('baseline_hash'))
        .where(B.workspace_id == workspace_id)
        .order_by(*_latest_ordering())
        .limit(1)
        .subquery()
    )
    has_blockers_col = exists(recurring_blockers(organisation_id).with_only_columns(literal(1)))
    dept_agg = (
        select(func.count(D2.id).label('dc'), func.coalesce(func.sum(D2.revision), 0).label('dr'),
               func.coalesce(func.sum(D2.catalogue_revision), 0).label('dcr'))
        .where(D2.organisation_id == organisation_id)
        .subquery()
    )
    pub_agg = (
        select(func.count(P.id).label('pc'), func.coalesce(func.sum(P.revision), 0).label('pr'),
               func.max(P.created_at).label('pa'), func.max(P.effective_until).label('pu'))
        .where(P.department_id == department_id)
        .subquery()
    )
    ws_agg = (
        select(func.count(W2.id).label('wc'), func.coalesce(func.sum(W2.revision), 0).label('wr'),
               func.coalesce(func.sum(W2.content_revision), 0).label('wcr'))
        .where(W2.department_id == department_id)
        .subquery()
    )
    columns = [
        shift_count_sq, people_count_sq, stored_check_stamp(workspace_id), W.validation.is_(None),
        D.revision, D.catalogue_revision, D.generation_defaults, D.display_settings,
        D.operating_calendar_id, D.weekend_days,
        Org.revision, Org.input_revision, Org.availability_revision, Org.timezone, Org.week_start,
        latest_baseline.c.baseline_id, latest_baseline.c.baseline_hash, has_blockers_col,
        dept_agg.c.dc, dept_agg.c.dr, dept_agg.c.dcr,
        pub_agg.c.pc, pub_agg.c.pr, pub_agg.c.pa, pub_agg.c.pu,
        ws_agg.c.wc, ws_agg.c.wr, ws_agg.c.wcr,
    ]
    if include_roles:
        RB, Ident = m.RoleBinding, m.Identity
        columns.append(row_revision_stamp(
            None,
            select(
                RB.id,
                _row_stamp_value_for_dialect(
                    dialect_name, RB.revision, RB.identity_id, RB.revoked, RB.role, RB.starts_on, RB.ends_on,
                    Ident.revision, Ident.disabled, Ident.person_id),
            ).select_from(RB).outerjoin(Ident, Ident.id == RB.identity_id).where(RB.department_id == department_id),
            dialect_name=dialect_name,
        ))
    return (
        select(*columns)
        .select_from(W)
        .join(D, D.id == W.department_id)
        .join(Org, Org.id == D.organisation_id)
        .outerjoin(latest_baseline, true())
        .join(dept_agg, true())
        .join(pub_agg, true())
        .join(ws_agg, true())
        .where(W.id == workspace_id)
    )


def _readiness_stamp(db, actor, workspace, *, include_roles=False):
    """Build an exact revision stamp plus scope/directory counts in one SQL query."""
    from .events import projection_expiry
    from .workspace_reads import _remember_no_recurring_blockers, check_stamp

    stmt = _readiness_stamp_query(db.get_bind().dialect.name, bool(include_roles))
    row = db.execute(stmt, {
        'workspace_id': workspace.id,
        'department_id': workspace.department_id,
        'organisation_id': actor.organisation_id,
    }).one()
    shift_count, people_count = int(row[0]), int(row[1])
    validation_stamp, validation_is_null = row[2], bool(row[3])
    dept_state = (row[4], row[5], row[6], row[7], row[8], row[9])
    org_state = (row[10], row[11], row[12], row[13], row[14])
    timezone = row[13]
    baseline_id, baseline_hash, has_blockers = row[15], row[16], bool(row[17])
    dept_agg_val = (row[18], row[19], row[20])
    pub_agg_val = (row[21], row[22], row[23], row[24])
    ws_agg_val = (row[25], row[26], row[27])
    role_stamp = row[28] if include_roles else None
    remember_baseline_hint(db, workspace, baseline_id, baseline_hash)
    _remember_no_recurring_blockers(db, actor.organisation_id, has_blockers)
    if validation_stamp is None and not validation_is_null:
        db.refresh(workspace, attribute_names=('validation',))
        validation_stamp = check_stamp(db, workspace)
    today = str(m.now().astimezone(ZoneInfo(timezone)).date())
    stamp = digest([
        _READINESS_CACHE_VERSION, FINGERPRINT_VERSION, current_toolchain_digest(),
        workspace.revision, workspace.content_revision, workspace.status,
        workspace.starts_on, workspace.ends_on, workspace.origin,
        workspace.base_publication_id, workspace.replaces_publication_id, workspace.context_draft_id,
        workspace.rule_adjustments, workspace.target_overrides,
        validation_stamp, validation_is_null,
        dept_state, org_state, (baseline_id, baseline_hash),
        projection_expiry(db, actor.organisation_id),
        *advice_cache_hint(workspace.status).values(),
        *draft_policy_hint(workspace).values(),
        *context_draft_hint(db, workspace).values(),
        dept_agg_val, pub_agg_val, ws_agg_val, role_stamp, today,
    ])
    return stamp, shift_count, people_count, validation_is_null


def _readiness_cache_get(engine, org_id, dept_id, workspace_id, stamp, session_key, scope_key):
    key = (ref(engine), org_id, dept_id, workspace_id, stamp, session_key, scope_key)
    with _READINESS_CACHE_LOCK:
        hit = _READINESS_CACHE.get(key)
        if hit is not None:
            _READINESS_CACHE.move_to_end(key)
            return hit[0], deepcopy(hit[1])
    return None


def _readiness_cache_put(engine, org_id, dept_id, workspace_id, stamp, session_key, scope_key, current_fp, result):
    engine_ref = ref(engine)
    key = (engine_ref, org_id, dept_id, workspace_id, stamp, session_key, scope_key)
    stored = (current_fp, deepcopy(result))
    with _READINESS_CACHE_LOCK:
        stale = [k for k in _READINESS_CACHE
                 if k[0]() is None or (k[0] == engine_ref and k[1] == org_id and k[2] == dept_id
                                       and k[3] == workspace_id and k[5] == session_key and k[6] == scope_key
                                       and k[4] != stamp)]
        for old_key in stale:
            _READINESS_CACHE.pop(old_key, None)
        _READINESS_CACHE[key] = stored
        _READINESS_CACHE.move_to_end(key)
        while len(_READINESS_CACHE) > _READINESS_CACHE_LIMIT:
            _READINESS_CACHE.popitem(last=False)


def context(db, actor, workspace_id, value, *, workspace=None, shift_count=None, people_count=None):
    require_role(actor, *PLANNER_ROLES)
    if workspace is None:
        workspace = scoped(db, m.Workspace, workspace_id, actor)
    count = (shift_count if shift_count is not None
             else db.scalar(select(func.count()).select_from(m.Shift).where(m.Shift.workspace_id == workspace.id)))
    require(count <= MAX_SCOPE_SHIFTS, 'STAFFING_SCOPE_LIMIT', 'Narrow the planning period to inspect recorded facts.', 409)
    people_count = (people_count if people_count is not None
                    else db.scalar(select(func.count()).select_from(m.Person).where(m.Person.organisation_id == actor.organisation_id)))
    require(people_count <= MAX_DIRECTORY_MATCHES, 'STAFFING_DIRECTORY_LIMIT',
            'The recorded directory exceeds the supported context size; no complete readiness claim is available.', 409)
    source = domain_snapshot(db, workspace)
    current = source['fingerprint']
    require(current == value.expected_fingerprint, 'STALE_INPUTS', 'Planning inputs changed; reload the rota.', 409)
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
    return workspace, source, shifts, result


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
    cache_eligible = _readiness_cache_eligible(db)
    workspace = shift_count = people_count = stamp = engine = session_key = scope_key = None
    if cache_eligible:
        require_role(actor, *PLANNER_ROLES)
        workspace = scoped(db, m.Workspace, workspace_id, actor, options=(
            defer(m.Workspace.validation), defer(m.Workspace.review_snapshot)))
        include_roles = bool(value.generation_scope is not None
                             and 'roles' in value.generation_scope.conditions.fields())
        stamp, shift_count, people_count, validation_is_null = _readiness_stamp(
            db, actor, workspace, include_roles=include_roles)
        require(shift_count <= MAX_SCOPE_SHIFTS, 'STAFFING_SCOPE_LIMIT',
                'Narrow the planning period to inspect recorded facts.', 409)
        require(people_count <= MAX_DIRECTORY_MATCHES, 'STAFFING_DIRECTORY_LIMIT',
                'The recorded directory exceeds the supported context size; no complete readiness claim is available.', 409)
        bind = db.get_bind()
        engine = getattr(bind, 'engine', bind)
        session_key = tuple(sorted(set(value.session_ids)))
        scope_key = (json.dumps(value.generation_scope.model_dump(mode='json'), sort_keys=True, separators=(',', ':'))
                     if value.generation_scope is not None else None)
        hit = _readiness_cache_get(engine, actor.organisation_id, actor.department_id,
                                   workspace.id, stamp, session_key, scope_key)
        if hit is not None:
            cached_fp, cached_result = hit
            require(cached_fp == value.expected_fingerprint, 'STALE_INPUTS',
                    'Planning inputs changed; reload the rota.', 409)
            return cached_result
        if not validation_is_null and 'validation' not in workspace.__dict__:
            db.refresh(workspace, attribute_names=('validation',))
    _, source, shifts, result = context(db, actor, workspace_id, value, workspace=workspace,
                                        shift_count=shift_count, people_count=people_count)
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
    if cache_eligible and engine is not None:
        _readiness_cache_put(engine, actor.organisation_id, actor.department_id,
                             workspace.id, stamp, session_key, scope_key, result['fingerprint'], result)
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
