"""Read-only, current rota summaries and department date gaps."""
from sqlalchemy import case, func, literal, select, union_all
from .job_slots import CHECK_NOT_STARTED, expired_validation
from apps.api import models as m
from apps.api.snapshots import cheap_fingerprints, domain_snapshot, fingerprints, workspace_shifts
from apps.api.workspace_baselines import workspace_generation_context, workspace_generation_defaults
from packages.domain.rota_summary import cause_summary, rota_summary, rota_coverage_gaps, fix_list_context, remember_fix_list
from packages.domain.serialization import json_value
from packages.domain.score import schedule_score, score_dependencies, settings_of, VERSION as SCORE_VERSION
from packages.domain.validation import evaluate


def coverage_gaps(db, department_id):
    rows = db.execute(select(m.Workspace.id, m.Workspace.starts_on, m.Workspace.ends_on).where(
        m.Workspace.department_id == department_id, m.Workspace.archived_at.is_(None)))
    return rota_coverage_gaps([dict(row._mapping) for row in rows])


def _check_status(db):
    missed = expired_validation(db) | ((m.Job.status == 'failed') & (m.Job.error_code == CHECK_NOT_STARTED))
    return case((missed, 'not_started'), else_=m.Job.status)


def _latest_validation_id(scope, latest):
    # Keep the time comparison a filter. With bare equality SQLite can search the global
    # status/time index for the same popular timestamp once per workspace.
    at_latest = (m.Job.created_at == latest.c.created_at).is_(True)
    return (select(m.Job.id).where(scope, m.Job.kind == 'validation', at_latest)
            .order_by(m.Job.seq.desc()).limit(1).correlate(latest).scalar_subquery())


def validation_job_stamp(db, *, department_id=None, workspace_id=None):
    """Bounded validation-only stamp; the general job stamp is job_reads.job_stamp."""
    scope = m.Job.department_id == department_id if department_id is not None else m.Job.workspace_id == workspace_id
    # Expose the fixed predicate of uq_jobs_live_validation to the planner. Scope stays bound.
    live = [literal(state, literal_execute=True) for state in ('queued', 'running')]
    in_flight_q = select(
        literal(0).label('part'), m.Job.id.label('job_id'), _check_status(db).label('status'),
    ).where(scope, m.Job.kind == literal('validation', literal_execute=True), m.Job.status.in_(live))
    latest = (select(func.max(m.Job.created_at).label('created_at'))
              .where(scope, m.Job.kind == 'validation').subquery())
    newest_q = (select(literal(1), _latest_validation_id(scope, latest), literal(None))
                .select_from(latest).where(latest.c.created_at.is_not(None)))
    combined = union_all(in_flight_q, newest_q).subquery()
    rows = db.execute(select(combined.c.part, combined.c.job_id, combined.c.status)
                      .order_by(combined.c.part, combined.c.job_id)).all()
    in_flight = tuple((job_id, status) for part, job_id, status in rows if part == 0)
    newest = next((job_id for part, job_id, _ in rows if part == 1), None)
    return in_flight, newest


NO_CHECK_JOB = dict(checking=False, check_status=None, check_queued_at=None, check_started_at=None, check_completed_at=None)


def checking_workspaces(db, workspace_ids):
    if not workspace_ids:
        return {}
    latest = (select(m.Job.workspace_id, func.max(m.Job.created_at).label('created_at'))
              .where(m.Job.workspace_id.in_(workspace_ids), m.Job.kind == 'validation')
              .group_by(m.Job.workspace_id).subquery())
    winner = _latest_validation_id(m.Job.workspace_id == latest.c.workspace_id, latest)
    rows = db.execute(select(m.Job.workspace_id, _check_status(db).label('status'), m.Job.created_at,
                             m.Job.started_at, m.Job.completed_at)
                      .select_from(latest).join(m.Job, m.Job.id == winner))
    # Keep all instants on the same attempt. A refusal can have a finish without a start.
    return {row.workspace_id: dict(checking=row.status in {'queued', 'running'}, check_status=row.status,
                                   check_queued_at=json_value(row.created_at), check_started_at=json_value(row.started_at),
                                   check_completed_at=json_value(row.completed_at))
            for row in rows}


def reusable_proof(check, *, publication=False, normalized=None):
    """Compact write-time proof of a check's structural reusability, without retaining findings or coverage."""
    import hashlib
    from packages.domain.input_manifest import FORMAT as MANIFEST_FORMAT
    from packages.contracts.schemas import ScheduleScore
    from packages.domain.rota_summary import normalized_check
    from pydantic import ValidationError

    if not isinstance(check, dict):
        return None
    input_manifest = check.get('input_manifest')
    manifest_components = input_manifest.get('components') if isinstance(input_manifest, dict) else None
    manifest_valid = (isinstance(input_manifest, dict)
                      and isinstance(manifest_components, dict)
                      and input_manifest.get('format') == MANIFEST_FORMAT
                      and isinstance(check.get('fingerprint'), str)
                      and input_manifest.get('token') == check.get('fingerprint')
                      and all(isinstance(manifest_components.get(key), str)
                              for key in ('content', 'mandatory_inputs', 'objective_inputs', 'toolchain')))
    fix_context = check.get('fix_list_context')
    quota_report = check.get('quota_report')
    if (check.get('_rounds_pending') or check.get('_ranked_pending') or not manifest_valid
            or not isinstance(fix_context, dict) or 'sessions' not in fix_context
            or check.get('scope')
            or not check.get('evaluated_at') or (not publication and '_session_parts' not in check)
            or not all(k in check for k in ('valid', 'error_count', 'warning_count', 'findings', 'coverage', 'contracts'))
            or not isinstance(check['findings'], list) or not isinstance(check['coverage'], list)
            or (not publication and not isinstance(check.get('_session_parts'), list))
            or (quota_report is not None and not isinstance(quota_report, dict))
            or (isinstance(quota_report, dict) and quota_report.get('complete') is False)):
        return None
    if not all(isinstance(f, dict) and f.get('severity') in ('error', 'warning', 'info')
               and isinstance(f.get('code'), str) and f['code'].strip() for f in check['findings']):
        return None
    if not all(isinstance(row, dict) and isinstance(row.get('shift_id'), str) and isinstance(row.get('status'), str)
               for row in check['coverage']):
        return None
    if (check['error_count'] != sum(f['severity'] == 'error' for f in check['findings'])
            or check['warning_count'] != sum(f['severity'] == 'warning' for f in check['findings'])
            or check['valid'] != (check['error_count'] == 0)):
        return None
    try:
        grouped = normalized if normalized is not None else normalized_check(check)
        score = ScheduleScore.model_validate(check.get('score'))
    except (ValidationError, KeyError, TypeError, ValueError, AttributeError):
        return None
    if (grouped['error_count'], grouped['warning_count']) != (check['error_count'], check['warning_count']):
        return None
    covered = sorted({row['shift_id'] for row in check['coverage']})
    return {
        'fingerprint': check['fingerprint'],
        'engine_version': check.get('engine_version'),
        'diagnostic_version': check.get('diagnostic_version'),
        'contracts': check.get('contracts'),
        'score_dependencies': check.get('score_dependencies'),
        'score_version': score.version,
        'score_settings': score.settings,
        'coverage_count': len(covered),
        'coverage_digest': hashlib.sha256('\n'.join(covered).encode('utf-8')).hexdigest(),
    }


def reusable_check(check, current_fingerprint, options, *, publication=False, normalized=None):
    """Legacy causes, partial checks and incomplete scores require a current read-only evaluation."""
    from packages.domain.input_manifest import FORMAT as MANIFEST_FORMAT
    from packages.contracts.schemas import ScheduleScore
    from packages.domain.finding_causes import DIAGNOSTIC_VERSION
    from packages.domain.validation import ENGINE_VERSION, check_contracts
    from pydantic import ValidationError
    if not isinstance(check, dict):
        return False
    input_manifest = check.get('input_manifest')
    manifest_components = input_manifest.get('components') if isinstance(input_manifest, dict) else None
    manifest_current = (isinstance(input_manifest, dict)
                        and isinstance(manifest_components, dict)
                        and input_manifest.get('format') == MANIFEST_FORMAT
                        and input_manifest.get('token') == current_fingerprint
                        and input_manifest.get('token') == check.get('fingerprint')
                        and all(isinstance(manifest_components.get(key), str)
                                for key in ('content', 'mandatory_inputs', 'objective_inputs', 'toolchain')))
    fix_context = check.get('fix_list_context')
    quota_report = check.get('quota_report')
    try:
        expected_dependencies = score_dependencies(options)
        expected_settings = settings_of(options)
    except (ValidationError, TypeError, ValueError):
        return False
    if (check.get('_rounds_pending') or check.get('_ranked_pending') or not manifest_current or check.get('fingerprint') != current_fingerprint
            or check.get('engine_version') != ENGINE_VERSION
            or not isinstance(fix_context, dict) or 'sessions' not in fix_context

            or check.get('diagnostic_version') != DIAGNOSTIC_VERSION or check.get('scope')
            or check.get('score_dependencies') != expected_dependencies
            or not check.get('evaluated_at') or (not publication and '_session_parts' not in check)
            or not all(k in check for k in ('valid', 'error_count', 'warning_count', 'findings', 'coverage', 'contracts'))
            or not isinstance(check['findings'], list) or not isinstance(check['coverage'], list)
            or (not publication and not isinstance(check.get('_session_parts'), list))
            or check['contracts'] != check_contracts()
            or (quota_report is not None and not isinstance(quota_report, dict))
            or (isinstance(quota_report, dict) and quota_report.get('complete') is False)):
        return False
    if not all(isinstance(f, dict) and f.get('severity') in ('error', 'warning', 'info')
               and isinstance(f.get('code'), str) and f['code'].strip() for f in check['findings']):
        return False
    if not all(isinstance(row, dict) and isinstance(row.get('shift_id'), str) and isinstance(row.get('status'), str)
               for row in check['coverage']):
        return False
    if (check['error_count'] != sum(f['severity'] == 'error' for f in check['findings'])
            or check['warning_count'] != sum(f['severity'] == 'warning' for f in check['findings'])
            or check['valid'] != (check['error_count'] == 0)):
        return False
    # Ungrouped historical findings count one issue several times: re-evaluate them instead of reusing their verdict.
    from packages.domain.rota_summary import normalized_check
    try:
        grouped = normalized if normalized is not None else normalized_check(check)
        score = ScheduleScore.model_validate(check.get('score'))
    except (ValidationError, KeyError, TypeError, ValueError, AttributeError):
        return False
    if (grouped['error_count'], grouped['warning_count']) != (check['error_count'], check['warning_count']):
        return False
    return score.version == SCORE_VERSION and score.settings == expected_settings


def _validation_contract():
    from packages.domain.input_manifest import FORMAT
    from packages.domain.validation import ENGINE_VERSION, check_contracts
    return [ENGINE_VERSION, check_contracts(), FORMAT]


def amendment_contract():
    from .published_changes import PUBLISHED_CHECK_VERSION
    return [PUBLISHED_CHECK_VERSION, *_validation_contract()]


def amendment_evidence(check):
    """Keep the scope proof and covered IDs, without copying findings or duty details into lists."""
    if not check or check.get('_rounds_pending') or check.get('_ranked_pending') or check.get('scope') != 'published_changes':
        return None
    manifest = check.get('input_manifest') or {}
    components = manifest.get('components') or {}
    quota = check.get('quota_report') or {}
    if not ('base_effective_until' in check and check.get('evaluated_at')
            and isinstance(check.get('findings'), list) and isinstance(check.get('coverage'), list)
            and all(isinstance(row, dict) and isinstance(row.get('shift_id'), str) for row in check['coverage'])
            and all(isinstance(components.get(key), str)
                    for key in ('content', 'mandatory_inputs', 'objective_inputs', 'toolchain'))
            and quota.get('context_complete', quota.get('complete', True))
            and manifest.get('token') and manifest['token'] == check.get('fingerprint')):
        return None
    hint = manifest.get('dirty_hint') or {}
    return {'base': check.get('base_publication_id'), 'until': check['base_effective_until'],
            'input': hint.get('input_revision'), 'availability': hint.get('availability_revision'),
            'contract': [check.get('published_check_version'), check.get('engine_version'),
                         check.get('contracts'), manifest.get('format')],
            'token': manifest['token'], 'covered': [row['shift_id'] for row in check['coverage']]}


def amendment_coverage(proof, current, base_id, until, organisation):
    # Change-list ownership can move the availability revision without changing the full token.
    # Surrounding duties of affected people may also appear in the amendment check.
    if (proof and current and proof['token'] == current and proof['contract'] == amendment_contract()
            and proof['base'] == base_id and proof['until'] == (until.isoformat() if until else None)
            and proof['input'] == organisation.input_revision
            and proof['availability'] == organisation.availability_revision):
        return set(proof['covered'])
    return None


def whole_check_contract():
    from packages.domain.finding_causes import DIAGNOSTIC_VERSION
    return [*_validation_contract(), DIAGNOSTIC_VERSION, SCORE_VERSION]


def display_contract():
    from .published_changes import PUBLISHED_CHECK_VERSION
    return [PUBLISHED_CHECK_VERSION, whole_check_contract()]


def whole_amendment_evidence(check):
    """Validate a complete score once. The reader still has to prove its settings and mode."""
    from packages.domain.input_manifest import digest
    if (not check or check.get('scope') or check.get('checking') or check.get('display_pending')
            or check.get('stale') or check.get('partial')):
        return None
    token = check.get('fingerprint')
    dependencies = check.get('score_dependencies')
    options = dependencies.get('options') if isinstance(dependencies, dict) else None
    if (not token or not isinstance(options, dict) or not isinstance(check.get('coverage'), list)
            or not all(isinstance(r, dict) and isinstance(r.get('shift_id'), str) for r in check['coverage'])):
        return None
    # The options here are historical JSON, not validated live department settings.
    from pydantic import ValidationError
    try:
        if not reusable_check(check, token, options):
            return None
    except ValidationError:
        return None
    hint = check['input_manifest'].get('dirty_hint') or {}
    return {'token': token, 'input': hint.get('input_revision'), 'availability': hint.get('availability_revision'),
            'dependencies': digest([whole_check_contract(), dependencies]),
            'covered': [row['shift_id'] for row in check['coverage']]}


def _whole_coverage(db, candidates, checks, current):
    """An unscoped amendment is a full check only while another workspace owns active changes."""
    from apps.api.workspace_baselines import seed_generation_defaults
    from packages.domain.input_manifest import digest
    from .published_changes import change_list_owners, has_active_changes, publication_swap

    W, P, D, O, L = m.Workspace, m.Publication, m.Department, m.Organisation, m.PublicationChangeList
    scopes = db.execute(select(W.id, P.id.label('base_id'), D.generation_defaults,
                               O.input_revision, O.availability_revision)
        .select_from(W).join(P, (P.id == W.base_publication_id) & (P.department_id == W.department_id))
        .join(D, D.id == W.department_id).join(O, O.id == D.organisation_id)
        .where(W.id.in_(candidates), ~publication_swap(W.id, P.id).exists())).all()
    if not scopes:
        return {}
    # Read each list once, even for many amendments of one publication.
    ownership = {row.publication_id: set(change_list_owners(row)) for row in db.execute(
        select(L.publication_id, L.workspace_id, L.changes).join(P, (P.id == L.publication_id)
            & (P.department_id == L.department_id)).where(P.id.in_({row.base_id for row in scopes})))
        if all(c.get('status') for c in row.changes) and has_active_changes(row)}
    seed_generation_defaults(db, [candidates[row.id] for row in scopes])
    covered = {}
    for row in scopes:
        proof = checks[row.id]['whole_amendment']
        owners = ownership.get(row.base_id)
        if (not owners or row.id in owners or proof['token'] != current[row.id]
                or proof['input'] != row.input_revision or proof['availability'] != row.availability_revision):
            continue
        options = workspace_generation_defaults(db, candidates[row.id], row)
        if proof['dependencies'] == digest([whole_check_contract(), score_dependencies(options)]):
            covered[row.id] = set(proof['covered'])
    return covered


def current_amendments(db, candidates, checks, current):
    """Batched display eligibility. Whole-rota evidence never grants command reuse."""
    if not candidates:
        return set()
    whole = {wid: workspace for wid, workspace in candidates.items() if checks[wid].get('whole_amendment')}
    covered = _whole_coverage(db, whole, checks, current) if whole else {}
    scoped = candidates.keys() - whole.keys()
    W, P, D, O = m.Workspace, m.Publication, m.Department, m.Organisation
    scopes = db.execute(select(W.id, P.id.label('base_id'), P.effective_until,
                               O.input_revision, O.availability_revision)
        .select_from(W).join(P, (P.id == W.base_publication_id) & (P.department_id == W.department_id))
        .join(D, D.id == W.department_id).join(O, O.id == D.organisation_id)
        .where(W.id.in_(scoped))).all() if scoped else ()
    for row in scopes:
        ids = amendment_coverage(checks[row.id].get('amendment'), current[row.id],
                                 row.base_id, row.effective_until, row)
        if ids is not None:
            covered[row.id] = ids
    fresh = set(covered)
    if covered:
        for wid, shift in db.execute(select(m.Shift.workspace_id, m.Shift.id)
                                     .where(m.Shift.workspace_id.in_(covered))):
            if shift not in covered[wid]:
                fresh.discard(wid)
            elif wid in whole:
                covered[wid].remove(shift)
    # Only scoped checks may carry surrounding duties.
    return {wid for wid in fresh if wid not in whole or not covered[wid]}


def saved_check_fresh(db, workspace, current):
    """Label stored evidence only after proving input currency and any amendment scope."""
    check = workspace.validation or {}
    if not current or check.get('fingerprint') != current:
        return False
    if not workspace.base_publication_id:
        return check.get('scope') != 'published_changes'
    if check.get('scope'):
        return current_check(db, workspace, current)
    proof = whole_amendment_evidence(check) if live_amendment(workspace) else None
    wid = workspace.id
    return bool(proof and wid in current_amendments(db, {wid: workspace}, {wid: {'whole_amendment': proof}},
                                                    {wid: current}))


def current_check(db, workspace, current_fingerprint=None, *, owned_shift_ids=None, normalized=None):
    """Stored evidence must match both current inputs and the evaluator contract."""
    check = workspace.validation
    current = current_fingerprint or fingerprints(db, [workspace])[workspace.id]
    department = db.get(m.Department, workspace.department_id)
    if workspace.base_publication_id:
        proof = amendment_evidence(check)
        if not proof:
            return False
        organisation = db.get(m.Organisation, department.organisation_id)
        base = db.execute(select(m.Publication.effective_until).where(
            m.Publication.id == workspace.base_publication_id,
            m.Publication.department_id == workspace.department_id)).one_or_none()
        if base is None:
            return False
        covered = amendment_coverage(proof, current, workspace.base_publication_id, base.effective_until, organisation)
        if covered is None:
            return False
    else:
        if not reusable_check(check, current, workspace_generation_defaults(db, workspace, department),
                              normalized=normalized):
            return False
        covered = {row['shift_id'] for row in check['coverage']}
    owned = owned_shift_ids if owned_shift_ids is not None else set(
        db.scalars(select(m.Shift.id).where(m.Shift.workspace_id == workspace.id)))
    return owned <= covered if workspace.base_publication_id else owned == covered


def current_check_from_stored(db, workspace, stored, current_fingerprint=None, *, owned_shift_ids=None):
    """Verify current_check from stored_check's compact reusable_proof without hydrating Workspace.validation."""
    if (workspace.base_publication_id or 'validation' in workspace.__dict__
            or not isinstance(stored, dict) or 'reusable_proof' not in stored):
        return current_check(db, workspace, current_fingerprint, owned_shift_ids=owned_shift_ids)
    proof = stored['reusable_proof']
    if not isinstance(proof, dict):
        return False
    import hashlib
    from packages.domain.finding_causes import DIAGNOSTIC_VERSION
    from packages.domain.validation import ENGINE_VERSION, check_contracts
    from pydantic import ValidationError

    current = current_fingerprint or fingerprints(db, [workspace])[workspace.id]
    if (not current or proof.get('fingerprint') != current
            or proof.get('engine_version') != ENGINE_VERSION
            or proof.get('diagnostic_version') != DIAGNOSTIC_VERSION
            or proof.get('contracts') != check_contracts()
            or proof.get('score_version') != SCORE_VERSION):
        return False
    department = db.get(m.Department, workspace.department_id)
    options = workspace_generation_defaults(db, workspace, department)
    try:
        expected_dependencies = score_dependencies(options)
        expected_settings = settings_of(options)
    except (ValidationError, TypeError, ValueError):
        return False
    if proof.get('score_dependencies') != expected_dependencies or proof.get('score_settings') != expected_settings:
        return False
    owned = (sorted(owned_shift_ids) if owned_shift_ids is not None
             else sorted(db.scalars(select(m.Shift.id).where(m.Shift.workspace_id == workspace.id))))
    return (len(owned) == proof.get('coverage_count')
            and hashlib.sha256('\n'.join(owned).encode('utf-8')).hexdigest() == proof.get('coverage_digest'))


def live_amendment(workspace):
    from .schedule import LIVE
    return bool(workspace.base_publication_id and workspace.archived_at is None and workspace.status in LIVE)


def named_inputs():
    """Every scheduling input with a name of its own: (model, name column). A later input joins without an edit here.

    A check shows no rota's, account's or organisation's name, and rotas are created all day."""
    from apps.api.snapshots import snapshot_input_specs
    found = {}
    for spec in snapshot_input_specs():
        columns = spec.model.__table__.c
        name = 'display_name' if spec.model is m.Person else 'name'
        if name in columns and spec.model not in (m.Workspace, m.Organisation):
            found[spec.model] = columns[name]
    return list(found.items())


def shown_names_stamp(db, organisation_id):
    """A digest of every name a stored check can show: the input fingerprint leaves labels out on purpose.

    Table columns, not mapped ones: one stored check serves every reader, so its stamp must not depend on whose
    private drafts the reader may see."""
    from .conditional_reads import row_revision_stamp
    departments = select(m.Department.__table__.c.id).where(m.Department.__table__.c.organisation_id == organisation_id)
    labels = []
    for model, name in named_inputs():
        columns = model.__table__.c
        owner = (columns.organisation_id == organisation_id if 'organisation_id' in columns
                 else columns.department_id.in_(departments))
        labels.append(select(columns.id, name.label('revision')).where(owner))
    return db.scalar(select(row_revision_stamp(db, union_all(*labels))))


def summary_check(db, workspace, *, include_shifts=True, current_fingerprint=None):
    # Hold the parent rows for the fingerprint and snapshot reads in this session.
    department, organisation, defaults = workspace_generation_context(db, workspace)
    if current_fingerprint is None:
        current_fingerprint = cheap_fingerprints(db, [workspace], checks={workspace.id: workspace.validation}).get(workspace.id)
    if current_fingerprint is None:
        current_fingerprint = fingerprints(db, [workspace])[workspace.id]
    validation = workspace.validation
    check_job = checking_workspaces(db, [workspace.id]).get(workspace.id, NO_CHECK_JOB)
    checking = check_job['checking']
    amendment = live_amendment(workspace)
    reuse = (saved_check_fresh(db, workspace, current_fingerprint) if amendment else
             not workspace.base_publication_id and reusable_check(validation, current_fingerprint, defaults))
    shifts = workspace_shifts(db, workspace.id) if reuse and include_shifts else None
    # A complete full check covers even cancelled/closed focus sessions. Missing rows are not a fresh summary.
    reuse = reuse and (amendment or not include_shifts or
                       {r['shift_id'] for r in validation['coverage']} == {s['id'] for s in shifts})
    retain = (not amendment
              and (checking or (validation or {}).get('scope') == 'command_changes')
              and (not workspace.base_publication_id or (validation or {}).get('scope') == 'published_changes')
              and isinstance((validation or {}).get('coverage'), list)
              and isinstance((validation or {}).get('findings'), list)
              and (validation.get('scope') == 'command_changes' or validation.get('evaluated_at')))
    if reuse or retain:
        if shifts is None and include_shifts:
            shifts = workspace_shifts(db, workspace.id)
        if include_shifts:
            # The fresh check already resolved derived recurrence closure without rebuilding all domain inputs.
            if validation.get('scope') == 'command_changes':
                from packages.domain.recurrence import inactive
                shifts = [s for s in shifts if not inactive(s)]
            else:
                active = {r['shift_id'] for r in validation['coverage'] if r['status'] not in {'closed', 'cancelled'}}
                shifts = [s for s in shifts if s['id'] in active]
        checked_at = validation.get('evaluated_at')
    else:
        from .read_projections import FINGERPRINT_VERSION, cached
        from packages.domain.input_manifest import digest
        # Scoped checks also compare against the base's mutable in-force window, outside the draft manifest.
        base_until = db.scalar(select(m.Publication.effective_until).where(
            m.Publication.id == workspace.base_publication_id,
            m.Publication.department_id == workspace.department_id)) if workspace.base_publication_id else None
        def build(_wid):
            data = db.info.get('read_snapshots', {}).get(workspace.id)
            if data is not None and data['fingerprint'] != current_fingerprint:
                data = None
            if workspace.base_publication_id:
                # The same amendment scope as the command gates, including current availability.
                from .planning import revalidate
                captured = []
                check = revalidate(db, workspace, store=False, data_out=captured, acquired_data=data, _skip_rounds=True)
                data = captured[0]
            else:
                if data is None:
                    data = domain_snapshot(db, workspace)
                check = evaluate(data, _skip_rounds=True)
                from apps.api.version import release_evidence
                check['release_evidence'] = release_evidence()
                check['score'] = schedule_score(data, check, data['department'].get('generation_defaults'))
                check['fix_list_context'] = fix_list_context(data)
                check['evaluated_at'] = m.now().isoformat()
                remember_fix_list(workspace.validation, check, accepted_issues=workspace.accepted_issues or [])
            focus = set(data['focus_ids'])
            return {'validation': check, 'shifts': [s for s in data['shifts'] if s['id'] in focus]}
        # Invalidate amendment projections when their check scope changes.
        from apps.api.publication_rules import SUPPORTED
        stamp = [FINGERPRINT_VERSION, SUPPORTED, shown_names_stamp(db, organisation.id), current_fingerprint, defaults,
                 workspace.validation, workspace.status, workspace.submitted_fingerprint, workspace.base_publication_id,
                 base_until.isoformat() if base_until else None]
        if workspace.base_publication_id:
            stamp.extend((display_contract(), organisation.input_revision, organisation.availability_revision))
        # Not the rows of the version before, `summary_check`: while both versions run during an update, each finds the
        # row it wrote. In one row they would take turns to work the same check out again.
        value = cached(db, {workspace.id: workspace}, 'summary_check_v2', {workspace.id: digest(stamp)}, build)[workspace.id]
        validation, shifts = value['validation'], value['shifts']
        checked_at = validation['evaluated_at']
    from .former_staff import published_check
    return current_fingerprint, {**published_check(db, workspace, validation), **check_job}, shifts or [], checked_at


def _score_fingerprint(data):
    from packages.domain.input_manifest import manifest
    # Score-only cache: effective safety facts/rules are already hashed; the live staleness marker also
    # includes frozen-out department advisories. Authoritative check currency must retain that marker.
    return manifest({**data, '_live_safety_staleness': None})['token']


def workspace_validation(db, workspace, current_fingerprint=None):
    """Read the current amendment check or the stored draft check and its current score."""
    from copy import deepcopy
    from apps.api.settings import quota_policy_limit
    from packages.domain.input_manifest import digest, toolchain
    from packages.domain.rota_summary import normalized_check
    from .published_changes import with_older_problems_setting
    from .read_projections import cached, CANONICAL_AUDIENCE
    if live_amendment(workspace):
        _, validation, _, _ = summary_check(db, workspace, include_shifts=False, current_fingerprint=current_fingerprint)
        return with_older_problems_setting(workspace, normalized_check(validation))
    check = with_older_problems_setting(workspace, workspace.validation) or {}
    validation = normalized_check(check) or {}
    if validation.get('display_pending'):
        from packages.domain.coverage import PENDING_ASSIGNMENT_COVERAGE, counted_sessions, replace_session_coverage
        if coverage := check.get(PENDING_ASSIGNMENT_COVERAGE):
            # The held findings have already been projected and must not add old deficits to the admitted rows.
            validation['coverage'] = replace_session_coverage(validation.get('coverage', []), coverage)
        organisation = db.get(m.Organisation, db.get(m.Department, workspace.department_id).organisation_id)
        validation['counted_shift_ids'] = counted_sessions(check, organisation.input_revision, organisation.availability_revision)
        return validation
    score = validation.get('score')
    if (validation.get('scope') != 'command_changes' or isinstance(score, dict) or not validation.get('evaluated_at')):
        return validation
    data = db.info.get('read_snapshots', {}).get(workspace.id)
    if data is None:
        data = domain_snapshot(db, workspace)
    defaults = data['department'].get('generation_defaults')
    def build(_wid):
        complete = evaluate(data, _skip_rounds=True)
        return schedule_score(data, complete, defaults)
    # Summary checks own complete findings/shifts; stored checks own compact retained evidence.
    # This actor-independent score has one replaceable row per workspace, never one row per stamp/reader.
    score = cached(db, [workspace.id], 'workspace_score', {workspace.id:
        digest([_score_fingerprint(data), workspace.validation, defaults, toolchain(quota_policy_limit())])}, build,
        audience=CANONICAL_AUDIENCE)[workspace.id]
    return {**validation, 'score': deepcopy(score)}


def _summary_with_fix_list(db, actor, workspace, *, group_version_id=None, compact=False):
    current_fingerprint, validation, shifts, checked_at = summary_check(db, workspace)
    from .published_changes import with_older_problems_setting
    summary = rota_summary(with_older_problems_setting(workspace, validation), shifts,
                           workspace.accepted_issues or [], compact=compact)
    summary['fix_list'].update(workspace_id=workspace.id, revision=workspace.revision, fingerprint=current_fingerprint)
    summary['fix_list']['summary'].update({key: validation[key] for key in NO_CHECK_JOB})
    from .acknowledged_gaps import review_items
    summary['fix_list']['review_items'] = review_items(workspace, current=summary['fix_list'])
    from .planning_groups import fix_list_context
    summary['fix_list'] = fix_list_context(db, actor, workspace, summary['fix_list'],
        group_version_id=group_version_id, validation=validation)
    # Beside the check, never a finding: what a rota may be submitted with, its score and its fingerprint stay as they were.
    from .duty_relative import rota_notices
    summary["fix_list"]["rule_notices"] = rota_notices(db, workspace.department_id, [workspace])[workspace.id]
    return current_fingerprint, checked_at, summary, validation


def workspace_fix_list(db, actor, workspace, *, group_version_id=None):
    """The Fix list of `workspace_summary`, without the session, finding and people projections beside it."""
    from .finding_privacy import redact_fix_list
    from .leave_disclosure import with_leave_wording
    _, _, summary, _ = _summary_with_fix_list(db, actor, workspace, group_version_id=group_version_id, compact=True)
    return with_leave_wording(db, actor, redact_fix_list(db, actor, summary['fix_list']))


def workspace_summary(db, actor, workspace, *, group_version_id=None):
    from .finding_privacy import redact_summary
    from .leave_disclosure import with_leave_wording
    from .operations import worker_heartbeat_max_age_seconds, worker_state
    from .people import current_people_counts
    current_fingerprint, checked_at, summary, validation = _summary_with_fix_list(db, actor, workspace, group_version_id=group_version_id)
    people = current_people_counts(db, actor)
    liveness = worker_state(db, m.now())
    summary = with_leave_wording(db, actor, redact_summary(db, actor, summary))
    from apps.api.version import release_evidence
    evidence = validation.get('release_evidence') or release_evidence()
    return {'workspace_id': workspace.id, 'revision': workspace.revision, 'fingerprint': current_fingerprint,
            'as_of': m.now().isoformat(), 'checked_at': checked_at, 'release_evidence': evidence,
            'worker_liveness': liveness['worker_liveness'],
            'worker_heartbeat_max_age_seconds': worker_heartbeat_max_age_seconds(db), **summary,
            'people': {key: people[key] for key in ('active_people', 'people_without_current_rank')},
            'coverage_gaps': [gap for gap in coverage_gaps(db, workspace.department_id)
                              if workspace.id in (gap['before_workspace_id'], gap['after_workspace_id'])]}


def workspace_worker_summary(db, workspace):
    """Return the bounded worker evidence projection without building a rota snapshot."""
    from .operations import worker_heartbeat_max_age_seconds, worker_state
    now = m.now()
    liveness = worker_state(db, now)
    return {
        'workspace_id': workspace.id,
        'revision': workspace.revision,
        'worker_liveness': liveness['worker_liveness'],
        'worker_heartbeat_max_age_seconds': worker_heartbeat_max_age_seconds(db),
        'checking': checking_workspaces(db, [workspace.id]).get(workspace.id, NO_CHECK_JOB)['checking'],
    }


def lean_fix_list(value):
    """Bounded reader projection over the canonical Fix-list causes."""
    from packages.contracts.schemas import FIX_ACTION_LABELS
    summary = value['summary']
    summary_keys = ('must', 'could', *NO_CHECK_JOB, 'population_note', *(('rules_note',) if summary.get('rules_note') else ()), 'since', 'checked_at',
                    'places_filled', 'places_total', 'places_open', 'checks_must', 'checks_could',
                    'fairness_checks', 'acknowledged', 'submit_blocked', 'submission_issue', 'score', 'uncapped_score')

    def action(row, cause_shift_ids):
        full_scope = row.get('scope') or {}
        scope = {
            'person_ids': list(full_scope.get('person_ids') or []),
            'dates': full_scope.get('dates') or {
                'starts_on': full_scope.get('starts_on'), 'ends_on': full_scope.get('ends_on')},
            'classification': full_scope.get('classification'),
            'prefills': list(full_scope.get('prefills') or []),
        }
        shift_ids = list(full_scope.get('shift_ids') or [])
        if shift_ids != list(cause_shift_ids or []):
            scope['shift_ids'] = shift_ids
        for key in ('shift_id', 'keep_existing'):
            if key in full_scope:
                scope[key] = full_scope[key]
        return {'kind': row['kind'], 'label': FIX_ACTION_LABELS[row['kind']],
                'available': row.get('available', True), 'unavailable_reason': row.get('unavailable_reason'),
                'scope': scope}

    def attribution(cause):
        value = cause.get('attribution')
        if not value:
            return None
        return {'kind': value.get('classification'), **{key: value.get(key) for key in (
            'classification', 'group_ids', 'responsible_group_ids', 'required_group_ids', 'complete')}}

    def first_rule(cause):
        for row in cause.get('rule_lines') or ():
            if row.get('rule_id'):
                return row
        for row in cause.get('evidence') or ():
            if row.get('rule_id'):
                detail = row.get('detail') or {}
                return {'rule_id': row['rule_id'], 'line_id': row.get('line_id') or detail.get('line_id'),
                        'slot': row.get('slot') or detail.get('slot')}
        return {}

    def cause_row(cause):
        where = cause.get('where')
        session_findings = dict(cause.get('session_findings') or {})
        session_keys = set(session_findings.values())
        finding_keys = []
        seen = set()
        for key in cause.get('finding_keys') or ():
            if key in session_keys or key in seen:
                continue
            seen.add(key)
            finding_keys.append(key)
        rule = first_rule(cause)
        return {
            'id': cause['id'], 'level': cause['level'], 'sentence': cause['sentence'],
            'shift_ids': list(cause.get('shift_ids') or []), 'group': cause.get('group'),
            'action': action(cause['action'], cause.get('shift_ids') or []),
            'fixes': [action(row, cause.get('shift_ids') or []) for row in cause.get('fixes', [])],
            'safety': cause['safety'], 'acknowledgeable': cause['acknowledgeable'], 'new': cause['new'],
            'detail_line': cause.get('detail_line', ''),
            'supervisor_shortfalls': list(cause.get('supervisor_shortfalls') or []),
            'where': {'label': where['label']} if isinstance(where, dict) and 'label' in where else None,
            'session_findings': session_findings, 'finding_keys': finding_keys,
            'person_ids': list(cause.get('person_ids') or []), 'rule_id': rule.get('rule_id'),
            'line_id': rule.get('line_id'), 'line': rule.get('line'), 'slot': rule.get('slot'),
            'source_kind': rule.get('source_kind'), 'policy_revision': rule.get('policy_revision'),
            'rule_version': cause.get('rule_version') if cause.get('rule_version') is not None else rule.get('policy_revision'),
            'remediation_type': cause.get('remediation_type'),
            'comparison': rule.get('comparison'), 'catalogue_id': rule.get('catalogue_id'),
            'adjustable': rule.get('adjustable'), 'exception_allowed': rule.get('exception_allowed'),
            'attribution': attribution(cause),
            'acknowledgement': cause.get('acknowledgement'),
            **{key: True for key in ('already_published', 'from_absence') if cause.get(key)},
            **({'absence_open': cause['absence_open']} if cause.get('absence_open') else {}),
        }

    return {**{key: value.get(key) for key in ('workspace_id', 'revision', 'fingerprint')},
            'summary': {key: summary.get(key) for key in summary_keys},
            'causes': [cause_row(cause) for cause in value['causes']],
            'review_items': value.get('review_items', []), 'planning_context': value.get('planning_context'),
            **({'rule_notices': value['rule_notices']} if 'rule_notices' in value else {})}


def workspace_cause_summary(db, actor, workspace, *, group_version_id=None):
    """Project only the fields used by the Fix-cause panel.

    The full summary retains session rows and evidence for command/lifecycle
    callers. The cause panel needs only the bounded references below.
    """
    current_fingerprint, validation, _, _ = summary_check(db, workspace, include_shifts=False)
    from .finding_privacy import redact_cause_summary
    from .leave_disclosure import with_leave_wording
    projected = with_leave_wording(
        db, actor, redact_cause_summary(db, actor, cause_summary(validation, workspace.accepted_issues or [])))
    return {'workspace_id': workspace.id, 'revision': workspace.revision,
            'fingerprint': current_fingerprint,
            **projected}
