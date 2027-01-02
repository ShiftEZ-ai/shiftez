"""Read projections leave immutable job inputs and detailed solver evidence in storage."""
from types import SimpleNamespace
from pydantic import TypeAdapter, ValidationError
from sqlalchemy import Integer, JSON, Text, bindparam, literal_column, and_, or_, case, cast, column, false, func, literal, select, true, tuple_, type_coerce
from sqlalchemy.dialects.postgresql import aggregate_order_by

from apps.api import models as m
from apps.api.errors import require
from apps.api.serialization import (CANDIDATE_EVIDENCE_REF, JOB_RESULT_VISIBILITY, PROPOSAL_DIGEST,
                                    PROPOSAL_DIGEST_VERSION, candidate_evidence_count, proposal_content_digest,
                                    effective_input_fingerprint, job_read_metadata, job_reconciliation_columns,
                                    job_result_metadata, job_result_projection, job_result_with_reconciliation,
                                    job_run_context, public_generation_result, public_job_reconciliation,
                                    reconciliation_metadata, without_round_evidence)
from packages.contracts.schemas import RankedTurnRow
from apps.api.serialization import (job_ids, projected_input_fingerprint, valid_candidate_rows, valid_result_shape)
from packages.domain.generation_outcome import unvalidated_checkpoint
from .generation_resume import generation_boolean, generation_flag

# The largest integer a SQLite or PostgreSQL bigint parameter binds.
SIGNED_BIGINT_MAX = 2 ** 63 - 1
# Stored ranked rows are checked against the page's own row schema before any reply is built from them.
RANKED_ROWS = TypeAdapter(list[RankedTurnRow])


def job_stamp(db, *, department_id=None, workspace_id=None, now=None, history=None,
              include_supersessions=True, supersession_workspace_id=None):
    """With `history`, also the ordered page visibility and the rotas of its runs, for a caller that might reuse it."""
    from .job_slots import expired_validation
    scope = (m.Job.department_id == department_id if department_id is not None
             else m.Job.workspace_id == workspace_id)
    totals = select(func.count(m.Job.id), func.coalesce(func.sum(m.Job.revision), 0),
        func.max(m.Job.revision), func.max(m.Job.created_at), func.count().filter(expired_validation(db, now))).where(scope)
    if include_supersessions:
        # A fill changes NULL to a list without a command revision and can affect
        # an older run on another page. Other job kinds stay NULL, so with the
        # total above a null count tracks every fill without inspecting the lists.
        pending = m.Job.supersedes.is_(None)
        if supersession_workspace_id is not None:
            pending = and_(pending, m.Job.workspace_id == supersession_workspace_id)
        totals = totals.add_columns(func.count().filter(pending))
    if history is None:
        return tuple(db.execute(totals).one())
    filters, offset, limit = history
    stamp = totals.subquery()
    versions = history_versions(db)
    sqlite = db.get_bind().dialect.name == 'sqlite'
    page = select(*([] if sqlite else versions),
                  case((m.Job.kind == 'generation', m.Job.workspace_id)).label('run_workspace_id'),
                  m.Job.id, m.Job.revision, m.Job.attempts,
                  m.Job.created_at, m.Job.seq).where(*filters).order_by(
                      m.Job.created_at.desc(), m.Job.seq.desc()).offset(offset).limit(limit).subquery()
    query = select(stamp, page.c.run_workspace_id, page.c.id, page.c.revision, page.c.attempts).select_from(
        stamp.outerjoin(page, true()))
    if sqlite:
        # SQLite can hash every candidate before sorting. Look up only the page's generation rows after LIMIT.
        query = query.outerjoin(m.Job, and_(m.Job.id == page.c.id, scope, page.c.run_workspace_id.is_not(None)))
    else:
        versions = [page.c[v.name] for v in versions]
    rows = db.execute(query.add_columns(*versions)
                      .order_by(page.c.created_at.desc(), page.c.seq.desc())).all()
    width = len(stamp.c)
    visibility = [tuple(row[width + 1:]) for row in rows if row.id is not None]
    return tuple(rows[0][:width]), visibility, {row.run_workspace_id for row in rows if row.run_workspace_id}


def currency_stamp(db, actor, workspace_ids):
    """What decides, besides a run's own row, whether the runs of these rotas are current: the marks of a stored
    fingerprint, each rota's own. The rotas and their baselines are one read, the linked earlier drafts at most one."""
    from apps.api.snapshots import context_draft_hints, remember_baseline_hint
    from apps.api.workspace_baselines import latest_baseline_id
    from .workspace_reads import fingerprint_environment
    if not workspace_ids:
        return None
    W, B = m.Workspace, m.WorkspaceBaseline
    rotas = db.execute(select(W.id, W.department_id, W.revision, W.content_revision, W.status, W.starts_on, W.context_draft_id,
                              B.id.label('baseline_id'), B.payload_hash).outerjoin(B, B.id == latest_baseline_id())
                       .where(W.id.in_(workspace_ids), W.department_id == actor.department_id).order_by(W.id)).all()
    contexts = context_draft_hints(db, rotas)
    return [fingerprint_environment(db, actor), *(
        (rota.id, rota.revision, rota.content_revision, rota.status,
         remember_baseline_hint(db, rota, rota.baseline_id, rota.payload_hash), contexts.get(rota.id)) for rota in rotas)]


def _build_history_versions(dialect_name):
    """Use the physical row version, even for a repair which did not bump revision."""
    if dialect_name == 'postgresql':
        # Moving an unchanged feasibility payload from staging to inline
        # storage does not change its public history or logical revision.
        return (case((m.Job.kind == 'generation', literal_column('jobs.xmin::text'))).label('xmin_text'),
                case((m.Job.kind == 'generation', literal_column('jobs.ctid::text'))).label('ctid_text'))
    # SQLite has no per-row MVCC identifier. Limit hashes to the requested page.
    return tuple(case((m.Job.kind == 'generation', func.sha256_hex(func.coalesce(source, '')))).label(name)
                 for name, source in (('source', m.Job.result), ('detail', m.Job.result_summary), ('indexed', m.Job.read_metadata)))


_HISTORY_VERSIONS = {'sqlite': _build_history_versions('sqlite'), 'postgresql': _build_history_versions('postgresql')}


def history_versions(db):
    dialect = db.get_bind().dialect.name
    return list(_HISTORY_VERSIONS.get(dialect) or _build_history_versions(dialect))


def _dialect_handle(dialect_name):
    return SimpleNamespace(get_bind=lambda: SimpleNamespace(dialect=SimpleNamespace(name=dialect_name)))


def json_fields(db, source, names, joins, *, known_object=False, path=()):
    """Parse a PostgreSQL JSON object once for all requested keys, keeping unrelated evidence in storage."""
    if db.get_bind().dialect.name == 'sqlite':
        return {key: source.op('->', return_type=JSON)('$.' + '.'.join((*path, key))) for key in names}
    for key in path:
        # A record of its own: a path expression named twice below would parse the whole stored document twice.
        source = json_fields(db, source, (key,), joins)[key]
    obj = source if known_object else case((func.json_typeof(source) == 'object', source), else_=literal({}, JSON))
    record = func.json_to_record(obj).table_valued(*(column(name, JSON) for name in names)).render_derived(
        with_types=True).lateral()
    joins.append(record)
    return {key: record.c[key] for key in names}


def _build_result_state_column(dialect_name):
    """Classify the same physical row as the projection. Keep large JSON out of the sort and the client."""
    db = _dialect_handle(dialect_name)
    sqlite = dialect_name == 'sqlite'
    root = func.json_type(m.Job.result) if sqlite else func.json_typeof(m.Job.result)
    joins = []
    identity = ('status', 'solver_status', 'algorithm_version', 'lookahead', 'proof_scope', 'completion', 'diagnostic_proposal')
    fields = (*identity, 'additions', 'removals', 'validation', 'optimality_proven', 'generation_outcome')
    raw = json_fields(db, m.Job.result, fields, joins, known_object=True)
    summary = json_fields(db, m.Job.result_summary, fields, joins, path=('result',))
    index = m.Job.read_metadata
    visible = generation_boolean(db, index, JOB_RESULT_VISIBILITY)
    # json_to_record maps both absent and JSON null to SQL NULL. Only absence is a legacy checkpoint.
    if sqlite:
        marker = generation_boolean(db, m.Job.result, 'checkpointed')
    else:
        flags = select(cast(m.Job.result['checkpointed'], Text).label('marker')).correlate(m.Job).offset(0).lateral()
        joins.append(flags)
        marker = flags.c.marker
    valid = generation_boolean(db, raw['validation'], 'valid')

    def field(source, key, child=None):
        value = source[key]
        if child is not None:
            value = value.op('->', return_type=JSON)(f'$.{child}' if sqlite else child)
        return cast(value, Text)

    def changed(key, child=None):
        path = ('result', key, child) if child else ('result', key)
        indexed = (index.op('->', return_type=Text)('$.' + '.'.join(path)) if sqlite else cast(index[path], Text))
        actual = field(raw, key, child)
        return or_(actual.is_distinct_from(field(summary, key, child)), and_(index.is_not(None),
                   func.nullif(actual, 'null').is_distinct_from(func.nullif(indexed, 'null'))))

    # A coupled search without a joint witness deliberately publishes no edits.
    terminal = and_(field(raw, 'status') == '"needs_more_time"', field(raw, 'solver_status') == '"UNKNOWN"',
                    or_(field(raw, 'lookahead') == '"coupled"', field(raw, 'proof_scope') == '"coupled_completion"'),
                    func.nullif(cast(raw['completion'].op('->')('$.witness_hash' if sqlite else 'witness_hash'), Text), 'null').is_(None)).is_(True)

    def changed_candidate_field(key, empty):
        source, saved = field(raw, key), field(summary, key)
        return and_(source.is_distinct_from(saved),
                    ~and_(terminal, (source == empty).is_(True), saved.is_(None)))

    disputed = or_(*(changed(key) for key in identity),
                   changed_candidate_field('additions', '[]'), changed_candidate_field('removals', '[]'),
                   changed_candidate_field('optimality_proven', 'false'),
                   changed('validation', 'error_count'), changed('validation', 'warning_count'),
                   and_(marker.is_distinct_from('true'), changed('validation', 'valid')),
                   # Summaries derive this field for older results that never stored it.
                   and_(func.nullif(field(raw, 'generation_outcome'), 'null').is_not(None),
                        changed('generation_outcome')))
    state = case((marker.is_not(None) & ~marker.in_(('true', 'false')), 'private'),
                 ((marker == 'true') & valid.in_(('true', 'false')).is_not(True), 'private'),
                 (disputed, 'absent'),
                 (marker.is_(None) | (marker == 'false'), 'ordinary'),
                 (valid == 'true', 'validated'), (valid == 'false', 'invalid'), else_='private')
    if joins:
        query = select(state).select_from(joins[0]).correlate(m.Job)
        for record in joins[1:]:
            query = query.join_from(joins[0], record, true())
        state = query.scalar_subquery()
    return case((m.Job.kind != 'generation', 'ordinary'),
                ((root == 'object').is_not(True), 'absent'),
                (visible.is_not(None) & (visible != 'true'), 'private'), else_=state)


_RESULT_STATE_COLUMN = {'sqlite': _build_result_state_column('sqlite'),
                        'postgresql': _build_result_state_column('postgresql')}


def result_state_column(db):
    dialect = db.get_bind().dialect.name
    expr = _RESULT_STATE_COLUMN.get(dialect)
    return expr if expr is not None else _build_result_state_column(dialect)


def unvalidated_checkpoint_column(db):
    return result_state_column(db).in_(('private', 'absent'))


def checkpoint_result(result, state):
    """A validated checkpoint is reviewable with gaps even after a formerly complete projection."""
    if state == 'absent':
        return None
    if state not in ('validated', 'invalid'):
        return result
    if not valid_result_shape(result) or not result or not result.get('status'):
        return None
    from packages.domain.generation_outcome import generation_outcome
    value = {**result, 'checkpointed': True,
             'validation': {**(result.get('validation') or {}), 'valid': state == 'validated'}}
    return {**value, 'generation_outcome': generation_outcome(value)}


def _search_seconds_column(db, source, path):
    if db.get_bind().dialect.name == 'sqlite':
        # Extract JSON directly because JSON_QUOTE(JSON_EXTRACT(...)) rounds floats.
        return source.op('->', return_type=JSON)('$.' + '.'.join(path))
    return source[path]


def legacy_generation_results(db, jobs, *, detail=False):
    # Recover only the public part of private stops, fenced by revision and attempt.
    if not jobs:
        return {}
    job, raw = m.Job, m.Job.result
    stop, conflict = raw['search_stop'], raw['conflict']
    unvalidated = unvalidated_checkpoint_column(db)
    marker = generation_boolean(db, raw, 'checkpointed')
    strict = and_(raw['status'].as_string() == 'requirements_conflict',
                  func.coalesce(conflict['input_fingerprint'].as_string(), job.input_fingerprint) == job.input_fingerprint,
                  conflict['strict_status'].as_string() == 'INFEASIBLE',
                  generation_flag(db, raw, 'conflict', 'implementation_error').is_not(True))
    explanation = case((strict, conflict), else_=literal(None, JSON)) if detail else literal(None, JSON)
    resumable = and_(generation_flag(db, raw, 'resume_available'), job.resume_state.is_not(None),
                     job.resume_checkpoint.is_not(None), job.status.in_(['succeeded', 'failed']))
    rows = db.execute(select(job.id, raw['status'].as_string(), raw['algorithm_version'].as_string(),
        raw['on_conflict'].as_string(), unvalidated, raw['stop_reason'].as_string(), stop['reason'].as_string(),
        _search_seconds_column(db, raw, ('search_stop', 'search_seconds')), strict, explanation, resumable)
        .where(tuple_(job.id, job.revision, job.attempts).in_(jobs), job.kind == 'generation',
               marker.is_(None) | marker.in_(('true', 'false')))).all()
    # A changed row cannot authorize disclosure through its earlier projection.
    overrides = dict.fromkeys(job_id for job_id, _, _ in jobs)
    for job_id, status, algorithm, on_conflict, private, stopped, reason, seconds, proved, proof, can_resume in rows:
        if not private:
            overrides.pop(job_id)
        else:
            overrides[job_id] = public_generation_result({'checkpointed': True, 'status': status,
                'algorithm_version': algorithm, 'on_conflict': on_conflict, 'stop_reason': stopped,
                'search_stop': {'reason': reason, 'search_seconds': seconds},
                'conflict': proof or ({'strict_status': 'INFEASIBLE'} if proved else {})}, can_resume=can_resume)
    return overrides


def private_results(db, classified, *, detail=False):
    versions = [(job.id, job.revision, job.attempts) for job, state in classified if state == 'private']
    safe = legacy_generation_results(db, versions, detail=detail)
    # A subsequent lookup may withhold more, never authorise the old summary.
    return {job.id: safe.get(job.id) for job, state in classified if state in ('private', 'absent')}


def metadata(job, *, load_legacy=True, legacy_results=None):
    projection = job.read_metadata
    if projection is None:
        projection = job_read_metadata(job.input_snapshot, job_result_with_reconciliation(job, job.result)) if load_legacy else {'input_snapshot': {}, 'result': None}
    # Missing retained context is unknown, not a request to reload the frozen input blob.
    if not isinstance(projection, dict):
        projection = {}
    if not isinstance(projection.get('input_snapshot'), dict):
        projection = {**projection, 'input_snapshot': {}, 'input_fingerprint': None}
    result = projection.get('result')
    if not valid_result_shape(result):
        result = None
    if legacy_results and job.id in legacy_results:
        manifest = (result or {}).get('generation_manifest')
        result = job_result_metadata(legacy_results[job.id])
        if isinstance(manifest, dict):
            # A retained launch can carry the old rollback and candidate evidence reference.
            from apps.api.workspace_baselines import generation_result_manifest
            result = {**(result or {}), 'generation_manifest': {**manifest, 'result': generation_result_manifest({})}}
    if isinstance((result or {}).get('reconciliation'), dict):
        receipt = public_job_reconciliation(result['reconciliation'])
        result = {key: value for key, value in result.items() if key != 'reconciliation'}
        if receipt is not None:
            result['reconciliation'] = reconciliation_metadata(receipt)
    return {**projection, 'input_snapshot': {'run_context': None, **projection['input_snapshot']}, 'result': result}


def receipt_bound(job, receipt):
    if (receipt.get('job_id', job.id) != job.id
            or receipt.get('source_fingerprint', job.input_fingerprint) != job.input_fingerprint):
        return False
    metadata = job.read_metadata if isinstance(job.read_metadata, dict) else {}
    result = metadata.get('result')
    projected = result.get('reconciliation') if isinstance(result, dict) else None
    if not isinstance(projected, dict) or projected.get('status') not in ('applied', 'undone'):
        return receipt['status'] not in ('applied', 'undone')
    # Apply adds population and application state after the selection was
    # hashed. Undo/Redo change only the projected status and revision.
    from apps.api.snapshots import snapshot_hash
    if (receipt['id'] != projected.get('id') or receipt['status'] != 'applied'
            or any(receipt.get(key) != projected.get(key) for key in ('population_recorded', 'population_people'))):
        return False
    selection = {key: value for key, value in receipt.items()
                 if key not in ('id', 'population_recorded', 'population_people', 'applied_at', 'applied_content_revision')}
    selection['status'] = 'partial' if receipt.get('conflicting_placements') else 'ready'
    return snapshot_hash(selection) == receipt['id']


def retained_reconciliations(db, classified):
    """Validate whole receipts before overlaying application state or paging."""
    from apps.api.errors import Problem
    from apps.api.input_changes import department_names, reconciliation_people

    candidates, subjects = {}, {}
    for job, state, raw in classified:
        if job.kind != 'generation' or state in ('private', 'absent'):
            continue
        receipt = public_job_reconciliation(raw)
        if receipt is None or not receipt_bound(job, receipt):
            continue
        try:
            people = set(reconciliation_people(receipt))
        except Problem as error:
            if error.code != 'INPUT_COMPARISON_UNAVAILABLE':
                raise
            continue
        candidates[job.id] = job, receipt, people
        subjects.setdefault(job.department_id, set()).update(people)
    permitted = {department: department_names(db, department, people).keys()
                 for department, people in subjects.items()}
    return {job.id: job_result_with_reconciliation(job, {'reconciliation': receipt})['reconciliation']
            for job, receipt, people in candidates.values() if people <= permitted[job.department_id]}


_RECONCILIATION_COLUMN = case((m.Job.kind == 'generation', job_reconciliation_columns()[0]))


def reconciliation_column():
    return _RECONCILIATION_COLUMN


def recover_quota_links(db, rows):
    """Older projections lack the linked-quota flag. Recover it once per page
    only for runs that could still be current without a manifest.
    """
    from packages.domain.generation import scheduler_version_stale

    pending = {(ident, revision, attempts): snapshot for ident, revision, attempts, kind, snapshot in rows
               if kind == 'generation' and snapshot.get('generation_engine') in ('cp_sat', 'legacy')
               and not snapshot.get('_deferred_generation') and 'input_manifest' not in snapshot
               and type(snapshot.get('_linked_quota')) is not bool and not scheduler_version_stale(snapshot, {})}
    if not pending:
        return
    job, source = m.Job, m.Job.input_snapshot

    def kind_at(*path):
        if db.get_bind().dialect.name == 'sqlite':
            return func.json_type(source, '$.' + '.'.join(path))
        return func.json_typeof(source[path])

    quota = kind_at('quota_context').is_not(None)
    linked = or_(kind_at('context_draft') != 'null', kind_at('workspace', 'context_draft_id') != 'null')
    versions = tuple_(job.id, job.revision, job.attempts)
    known = dict(db.execute(select(job.id, and_(quota, linked.is_(True))).where(
        versions.in_(list(pending)), job.kind == 'generation')).all())
    for (ident, _, _), snapshot in pending.items():
        # A different lease cannot vouch for the older run.
        snapshot['_linked_quota'] = known.get(ident, True)


def projected_job_metadata(db, classified):
    legacy = private_results(db, [(job, state) for job, state, _ in classified])
    receipts = retained_reconciliations(db, classified)
    projections = {}
    for job, state, raw in classified:
        projection = metadata(job, load_legacy=False, legacy_results=legacy)
        if state == 'absent':
            # Queued continuations can settle before the first search. Keep only
            # their own sanitized launch, never a successful proposal with no source.
            launch = (projection['result'] or {}).get('generation_manifest')
            owner = launch.get('job') if isinstance(launch, dict) else None
            workspace = launch.get('workspace') if isinstance(launch, dict) else None
            if (job.status not in ('queued', 'running', 'failed', 'cancelled')
                    or not isinstance(owner, dict) or owner.get('id') != job.id or owner.get('run_id') != job.id
                    or owner.get('requester') != job.requested_by
                    or not isinstance(workspace, dict) or workspace.get('id') != job.workspace_id
                    or launch.get('input_fingerprint') != job.input_fingerprint):
                projection['result'] = None
        elif state in ('validated', 'invalid'):
            projection['result'] = job_result_metadata(checkpoint_result(projection['result'], state))
        if job.kind == 'generation' and projection['result'] is not None:
            result = {key: value for key, value in projection['result'].items() if key != 'reconciliation'}
            receipt = receipts.get(job.id)
            if receipt is not None:
                result['reconciliation'] = reconciliation_metadata(receipt)
            projection['result'] = result
        projections[job.id] = projection
    recover_quota_links(db, ((job.id, job.revision, job.attempts, job.kind, projections[job.id]['input_snapshot'])
                             for job, _, _ in classified))
    return projections


def job_event_focus(db, job):
    """Never disclose an earlier attempt's events using a later attempt's selection."""
    ids = db.scalar(select(m.Job.input_snapshot['focus_ids']).where(
        m.Job.id == job.id, m.Job.revision == job.revision, m.Job.attempts == job.attempts))
    return ids if job_ids(ids) else []


def legacy_run_context(db, job):
    """Rebuild the old detail context from selected duty headers and dates only."""
    source = m.Job.input_snapshot
    version = (m.Job.id == job.id, m.Job.revision == job.revision, m.Job.attempts == job.attempts)
    row = db.execute(select(source['workspace', 'starts_on'].as_string(), source['workspace', 'ends_on'].as_string(),
        source['generation_session_ids'], source['focus_ids']).where(*version)).one_or_none()
    if row is None:
        return None
    start, end, selected, focus = row
    ids = selected if selected is not None else focus
    if not (start and end) or not job_ids(ids) or not job_ids(focus):
        return None
    postgres = db.bind.dialect.name == 'postgresql'
    if postgres:
        shifts = case((func.json_typeof(source['shifts']) == 'array', source['shifts']), else_=literal([], JSON))
        entries = func.json_array_elements(shifts).table_valued(column('value', JSON)).render_derived()
    else:
        entries = func.json_each(source, '$.shifts').table_valued(column('value', JSON), column('type'))
    # SQLite returns unquoted text for primitive entries. Only objects can be duty headers.
    shift = entries.c.value if postgres else case((entries.c.type == 'object', entries.c.value), else_=literal({}, JSON))
    fields = [shift[key].as_string().label(key) for key in ('id', 'start', 'end')]
    fields.append(shift['service_ids'].label('service_ids'))
    shifts = db.execute(select(*fields).select_from(m.Job).join(entries, true()).where(
        *version, fields[0].in_(ids))).mappings().all() if ids else []
    return job_run_context({'workspace': {'starts_on': start, 'ends_on': end}, 'focus_ids': ids, 'shifts': shifts})


def _build_status_metadata_query(dialect_name, has_version):
    from apps.api.serialization import JOB_INPUT_FIELDS, JOB_SUMMARY_FIELDS
    from .hand_over import KEY as HANDED_OVER
    from .recovery_wait import KEY as RECOVERY_WAIT
    db = _dialect_handle(dialect_name)
    inputs = tuple(key for key in JOB_INPUT_FIELDS if key not in {'bindings', 'currency_hint', 'input_manifest', 'generation_manifest'})
    paths = (('generation_outcome',), ('status',), ('algorithm_version',), ('diagnostic_proposal',), ('change_count',),
             ('solver_status',), ('score',), ('score_completed',), ('search_elapsed_seconds',), ('search_stop',),
             ('stop_reason',), ('continuation',), ('on_conflict',), ('resume_available',),
             ('planning_group_version_id',), ('planning_context',), ('lookahead',), ('proof_scope',), ('completion',),
             ('error_detail',), ('generation_scope',), ('generation_scope_source',),
             *(('validation', key) for key in ('valid', 'error_count', 'warning_count')),
             *(('summary', key) for key in JOB_SUMMARY_FIELDS))
    boolean_paths = frozenset({('validation', 'valid'), ('score_completed',), ('diagnostic_proposal',), ('resume_available',)})
    # PostgreSQL parses a JSON document again for every path expression, and a kept run's metadata holds its whole
    # reconciliation. Take each part's fields in one pass there, and read deeper paths from those small values.
    sqlite, joins = dialect_name == 'sqlite', []
    parts = {} if sqlite else {
        'input_snapshot': json_fields(db, m.Job.read_metadata, [*inputs, 'input_manifest', 'generation_manifest'],
                                      joins, path=('input_snapshot',)),
        'result': json_fields(db, m.Job.read_metadata, [*dict.fromkeys(path[0] for path in paths), 'generation_manifest'],
                              joins, path=('result',))}

    def at(*path):
        """One value of the read metadata. A JSON null reads as absent here: `metadata_type` tells them apart."""
        if sqlite and path == ('input_snapshot', '_linked_quota'):
            # JSON_EXTRACT coerces booleans to integers, losing the proof's type.
            return m.Job.read_metadata.op('->', return_type=JSON)('$.' + '.'.join(path))
        if len(path) < 2 or path[0] not in parts:
            return m.Job.read_metadata[path]
        value = parts[path[0]][path[1]]
        return value[path[2:]] if len(path) > 2 else value

    result_columns = []
    for path in paths:
        result_path = ('result', *path)
        if path in boolean_paths:
            col = (generation_boolean(db, m.Job.read_metadata, *result_path) if sqlite
                   else generation_boolean(db, at(*result_path[:2]), *result_path[2:]))
        elif path == ('search_elapsed_seconds',):
            col = _search_seconds_column(db, m.Job.read_metadata, result_path) if sqlite else at(*result_path)
        else:
            col = at(*result_path)
        result_columns.append(col)

    def metadata_type(*path, exact=False):
        if sqlite:
            return func.json_type(m.Job.read_metadata, '$.' + '.'.join(path))
        # Only `exact` tells a JSON null from an absent key.
        return func.json_typeof(m.Job.read_metadata[path] if exact else at(*path))

    def input_type(*path):
        return metadata_type('input_snapshot', *path, exact=True)

    def digest(*path):
        # Read one extra character to reject a matching prefix on a longer string.
        return case((metadata_type(*path).in_(('text', 'string')),
                     func.substr(at(*path).as_string(), 1, 65)))

    def launch_columns(source):
        path = (source, 'generation_manifest')
        generation = (*path, 'generation')
        return (metadata_type(*path), metadata_type(*generation),
                *(item for key in ('toolchain', 'build_digest')
                  for item in (metadata_type(*generation, key), digest(*generation, key))))

    input_launch = launch_columns('input_snapshot')
    query = select(*[at('input_snapshot', key) for key in inputs],
        *result_columns, input_type('generation_engine'), input_type('input_manifest'),
        digest('input_snapshot', 'input_manifest', 'components', 'toolchain'),
        digest('input_snapshot', 'input_manifest', 'token'),
        *input_launch, *launch_columns('result'),
        metadata_type('input_fingerprint', exact=True), m.Job.read_metadata['input_fingerprint'].as_string(),
        m.Job.input_fingerprint, input_type(),
        _RESULT_STATE_COLUMN[dialect_name] if dialect_name in _RESULT_STATE_COLUMN else _build_result_state_column(dialect_name),
        m.Job.kind, m.Job.status, m.Job.revision, m.Job.attempts, m.Job.read_metadata[RECOVERY_WAIT],
        m.Job.read_metadata[HANDED_OVER]
        ).select_from(m.Job)
    for part in joins:
        query = query.join(part, true())
    query = query.where(m.Job.id == bindparam('job_id'))
    if has_version:
        query = query.where(m.Job.revision == bindparam('revision'), m.Job.attempts == bindparam('attempts'))
    return query, inputs, paths, boolean_paths, len(input_launch)


_STATUS_METADATA_QUERIES = {
    ('sqlite', False): _build_status_metadata_query('sqlite', False),
    ('sqlite', True): _build_status_metadata_query('sqlite', True),
    ('postgresql', False): _build_status_metadata_query('postgresql', False),
    ('postgresql', True): _build_status_metadata_query('postgresql', True),
}


def status_metadata(db, job_id, *, version=None):
    """Select status facts only; retained reconciliation checks and manifests can be arbitrarily large."""
    from .hand_over import KEY as HANDED_OVER
    from .recovery_wait import KEY as RECOVERY_WAIT
    dialect = db.get_bind().dialect.name
    key = (dialect, version is not None)
    query, inputs, paths, boolean_paths, input_launch_len = (
        _STATUS_METADATA_QUERIES.get(key) or _build_status_metadata_query(*key))
    params = {'job_id': job_id} if version is None else {'job_id': job_id, 'revision': version[0], 'attempts': version[1]}
    values = db.execute(query, params).one_or_none()
    if values is None:
        # A new lease or completion intervened. Never attach its evidence to the previous status.
        return {'input_snapshot': {}, 'result': None, 'input_fingerprint': None}
    snapshot = {key: value for key, value in zip(inputs, values[:len(inputs)]) if value is not None}
    offset = len(inputs) + len(paths)
    (engine_type, manifest_type, saved, token, *launch_values, fingerprint_type, metadata_fingerprint,
     column_fingerprint, snapshot_type, state, kind, status, revision, attempts, waiting, handed) = values[offset:]
    metadata_missing = snapshot_type != 'object'
    if engine_type == 'null':
        snapshot['generation_engine'] = None
    if manifest_type is not None:
        snapshot['input_manifest'] = {'components': {'toolchain': saved}, 'token': token} if saved else {}
    recover_quota_links(db, [(job_id, revision, attempts, kind, snapshot)])

    def launch_projection(parts):
        launch_type, generation_type, tool_type, tools, build_type, build = parts
        if launch_type in (None, 'null'):
            return None
        if generation_type != 'object':
            return {}
        return {'generation': {key: value if value is not None else False
                               for key, kind, value in (('toolchain', tool_type, tools), ('build_digest', build_type, build))
                               if kind not in (None, 'null')}}

    if (launch := launch_projection(launch_values[:input_launch_len])) is not None:
        snapshot['generation_manifest'] = launch
    result = {}
    for path, value in zip(paths, values[len(inputs):offset]):
        if path in boolean_paths:
            if value in (None, 'null'):
                continue
            if value not in ('true', 'false'):
                result = None
                break
            value = value == 'true'
        if value is not None:
            if len(path) == 1:
                result[path[0]] = value
            else:
                result.setdefault(path[0], {})[path[1]] = value
    if state == 'private':
        result = legacy_generation_results(db, [(job_id, revision, attempts)]).get(job_id)
    else:
        result = checkpoint_result(result, state)
    if (result or status in ('queued', 'running')) and (
            launch := launch_projection(launch_values[input_launch_len:])) is not None:
        result = {**(result or {}), 'generation_manifest': launch}
    projection = {'input_snapshot': snapshot, 'result': result}
    if fingerprint_type is not None:
        projection['input_fingerprint'] = metadata_fingerprint if fingerprint_type in ('string', 'text') else None
    fingerprint = None if metadata_missing else projected_input_fingerprint(
        projection, lambda: column_fingerprint, require_frozen=kind == 'generation' and status != 'succeeded')
    return {'input_snapshot': snapshot,
            'result': job_result_metadata(result, include_error_detail=True) if result else None,
            # A null projection has no safe fingerprint.  In particular, never expose
            # the deferred request token stored in jobs.input_fingerprint.
            'input_fingerprint': fingerprint,
            RECOVERY_WAIT: waiting, HANDED_OVER: handed}


def complete_validation_delta(db, job, workspace, *, actor=None):
    """Return the compact terminal-check envelope used by the planner settle path.

    The retained projection is the public validation result without private
    evaluator inputs/evidence. Missing projections intentionally return None so
    callers fall back to the authoritative workspace read.
    """
    if job.kind != 'validation' or job.status != 'succeeded':
        return None
    projection = job.result_summary or {}
    result = projection.get('result')
    if not isinstance(result, dict):
        return None
    checked_revision = result.get('checked_revision')
    if type(checked_revision) is not int:
        return None
    validation = result.get('validation') if isinstance(result.get('validation'), dict) and 'findings' not in result else result
    if not isinstance(validation, dict) or not isinstance(validation.get('findings'), list) or not isinstance(validation.get('coverage'), list):
        return None
    from apps.api.snapshots import cheap_fingerprints
    from packages.domain.rota_summary import normalized_check
    watermark = validation.get('fingerprint')
    current = (workspace.status == 'draft' and workspace.archived_at is None and checked_revision == workspace.revision
               and bool(watermark) and watermark == cheap_fingerprints(
                   db, [workspace], checks={workspace.id: projection}).get(workspace.id))
    partial = bool(validation.get('scope') or validation.get('checking'))
    if current and workspace.base_publication_id:
        from .rota_summary import saved_check_fresh
        stored = workspace.validation or {}
        current = (stored.get('scope') == validation.get('scope')
                   and stored.get('evaluated_at') == validation.get('evaluated_at')
                   and saved_check_fresh(db, workspace, watermark))
    summary = None
    if current and not partial:
        from .planning import health
        # Fix list grouping needs the stored check's context, which the job projection omits.
        stored = workspace.validation or {}
        if (stored.get('fingerprint') == watermark and stored.get('evaluated_at') == validation.get('evaluated_at')
                and not (stored.get('scope') or stored.get('checking'))):
            summary = {**health(workspace, validation=stored), 'fresh': True}
    # Read after the fingerprint was confirmed, so an input change in between can only make this newer, never older. A
    # save's reply names these too; its own fingerprint is provisional while its check is pending.
    inputs = db.execute(select(m.Organisation.input_revision, m.Organisation.availability_revision).join(
        m.Department, m.Department.organisation_id == m.Organisation.id).where(
        m.Department.id == workspace.department_id)).one()
    manifest = projection.get('input_manifest')
    dirty_hint = manifest.get('dirty_hint') if isinstance(manifest, dict) else None
    inputs_verified = (
        isinstance(dirty_hint, dict)
        and dirty_hint.get('input_revision') == inputs.input_revision
        and dirty_hint.get('availability_revision') == inputs.availability_revision
        and dirty_hint.get('content_revision') == workspace.content_revision
    )
    checked_inputs = None
    extra = {}
    if current and not partial and summary is not None and not workspace.base_publication_id and inputs_verified:
        from .read_projections import input_stamp
        request_key = db.scalar(select(m.Job.input_snapshot['validation_request_key'].as_string())
                                .where(m.Job.id == job.id))
        checked_inputs = {
            'workspace_id': workspace.id,
            'revision': checked_revision,
            'content_revision': workspace.content_revision,
            'input_revision': inputs.input_revision,
            'availability_revision': inputs.availability_revision,
            'fingerprint': watermark,
            'matches_queued_inputs': bool(request_key) and request_key == input_stamp(db, workspace),
        }
        if actor is not None:
            from . import reviews
            from .planning import edit_availability
            from .workspace_access import access_record
            undo, can_redo = edit_availability(db, actor, workspace)
            extra.update(
                can_undo=undo['can_undo'],
                undo_edit=undo['undo_edit'],
                can_redo=can_redo,
                reviewer_involved=reviews.contributed(db, workspace, actor.identity_id),
            )
            if access_record(db, workspace)['purpose'] == 'integrated':
                from .rota_summary import workspace_fix_list
                combined = workspace_fix_list(db, actor, workspace)
                extra.update(
                    review_items=combined['review_items'],
                    planning_context=combined['planning_context'],
                    linked_summary=combined['planning_context']['held'],
                )
    projected_validation = {key: value for key, value in validation.items()
                            if key not in ('checked_revision', 'submission_issue')}
    projected_validation = without_round_evidence(normalized_check(projected_validation))
    if actor is not None:
        from .series_conflicts import finding_actions
        projected_validation = finding_actions(db, actor, projected_validation)
    return {'kind': 'complete_check', 'workspace_id': workspace.id, 'revision': checked_revision,
            'current_input_revision': inputs.input_revision, 'current_availability_revision': inputs.availability_revision,
            'current_fingerprint': watermark, 'partial': partial, 'stale': not current,
            'checked_inputs': checked_inputs,
            'validation': projected_validation, 'health': summary, **extra}


def result_stale(job, projection, current_fingerprint, source_digest, *, input_fingerprint=...):
    """One currency classifier for history, Home and detail; absent evidence is unknown."""
    from .jobs import projected_scheduler_stale
    from apps.api.snapshots import input_current
    if (isinstance(projection.get('input_snapshot'), dict)
            and projection['input_snapshot'].get('_deferred_generation')):
        return None
    if input_fingerprint is ...:
        input_fingerprint = effective_input_fingerprint(job, projection=projection)
    if input_fingerprint is None:
        return None
    snapshot, result = projection['input_snapshot'], projection['result'] or {}
    engine = snapshot.get('generation_engine')
    if engine not in ('cp_sat', 'legacy'):
        return None
    version_stale = projected_scheduler_stale(snapshot, result)
    current = input_current(input_fingerprint, current_fingerprint)
    if current is None:
        return True if version_stale else None
    if not current or version_stale:
        return True
    if not result.get('algorithm_version'):
        return None
    if snapshot.get('generation_scope') is not None:
        if not snapshot.get('generation_scope_source') or not result.get('generation_scope_source') or result.get('generation_scope') is None:
            return None
        return (source_digest is None or snapshot['generation_scope_source'] != source_digest
                or result['generation_scope_source'] != source_digest or result['generation_scope'] != snapshot['generation_scope'])
    return False


def generation_currency(job, projection, *, stale, can_recheck=False, superseded=False, deferred=None):
    """Classify one generation read; deferred preparation always wins over stale checks."""
    if deferred is None:
        snapshot = projection.get('input_snapshot') if isinstance(projection, dict) else None
        deferred = isinstance(snapshot, dict) and snapshot.get('_deferred_generation') is True
    if deferred:
        return 'preparing'
    if superseded:
        return 'superseded'
    if stale is None or (stale and not can_recheck):
        return 'unknown'
    return 'revalidation_required' if stale else 'current'


def current_source_digest():
    from .jobs import catalogue_proof_identity
    identity = catalogue_proof_identity()
    return identity['source_digest'] if identity else None


def proposals(db, actor, workspaces):
    """Read ranked job metadata for at most one eligible candidate per visible draft."""
    from sqlalchemy.orm import load_only
    from apps.api.serialization import job_outcome
    if not actor.permits('coordinator'):
        return {}
    drafts = {w.id: w for w in workspaces if w.status == 'draft'}
    if not drafts:
        return {}
    from .jobs import superseded_flag
    fields = load_only(m.Job.id, m.Job.kind, m.Job.status, m.Job.revision, m.Job.attempts, m.Job.workspace_id,
                       m.Job.department_id, m.Job.input_fingerprint, m.Job.read_metadata, m.Job.created_at)
    base = select(m.Job, superseded_flag(db, m.Job), result_state_column(db), reconciliation_column()).options(fields)
    if len(drafts) == 1:
        wid = next(iter(drafts))
        # SQLite can evaluate the correlated supersession checks for every row it sorts.
        # Pick the ID first, then inspect just that run in the same statement.
        latest = select(m.Job.id).where(
            m.Job.department_id == actor.department_id, m.Job.workspace_id == wid,
            m.Job.kind == 'generation', m.Job.status == 'succeeded'
        ).order_by(m.Job.created_at.desc(), m.Job.seq.desc()).limit(1).correlate(None).scalar_subquery()
        rows = db.execute(base.where(m.Job.id == latest)).all()
    else:
        ranked = select(m.Job.id, func.row_number().over(partition_by=m.Job.workspace_id,
            order_by=(m.Job.created_at.desc(), m.Job.seq.desc())).label('position')).where(
                m.Job.department_id == actor.department_id, m.Job.workspace_id.in_(drafts),
                m.Job.kind == 'generation', m.Job.status == 'succeeded').subquery()
        rows = db.execute(base.join(ranked, ranked.c.id == m.Job.id).where(ranked.c.position == 1)).all()
    projections = projected_job_metadata(db, [(job, state, receipt) for job, _, state, receipt in rows])
    found = {}
    for job, superseded, _, _ in rows:
        projection = projections[job.id]
        result = projection['result'] or {}
        outcome = job_outcome('succeeded', result)
        if outcome in {'complete', 'partial'} and not result.get('applied'):
            found[job.workspace_id] = {'job_id': job.id, 'outcome': outcome, 'created_at': job.created_at,
                                       'summary': result.get('summary') or {},
                                       'currency': generation_currency(job, projection, stale=None,
                                                                        superseded=superseded),
                                       'reconciliation': result.get('reconciliation')}
    return found


_COMPLETED_FEASIBILITY_PAYLOAD = select(m.JobFeasibilityResult.payload).where(
    m.JobFeasibilityResult.job_id == m.Job.id, m.JobFeasibilityResult.attempt == m.Job.attempts,
    m.Job.kind == 'feasibility', m.Job.status == 'succeeded',
).correlate(m.Job).scalar_subquery()


def completed_feasibility_payload():
    return _COMPLETED_FEASIBILITY_PAYLOAD


def full_job_result(db, job):
    if job.kind == 'feasibility' and job.status == 'succeeded':
        stored = db.scalar(select(completed_feasibility_payload()).select_from(m.Job).where(m.Job.id == job.id))
        if stored is not None:
            return stored
    return job.result


def proposal_identity(job_id, fingerprint, completed_at, content):
    """One run's reviewable result: its inputs and the versioned digest of its whole stored result.

    `content` is `proposal_content_digest`: changes, named links, validation, status, proofs, history, evidence and
    diagnostics, never a later receipt, so an unchanged result stays retryable. A result without a current digest
    (a legacy row, a projection never written) has no identity: it cannot be bound to a review, and a strict result
    is then refused rather than identified by its inputs alone.
    """
    from packages.domain.input_manifest import digest
    if not isinstance(content, dict) or content.get('version') != PROPOSAL_DIGEST_VERSION:
        return None
    stamp = completed_at.isoformat() if hasattr(completed_at, 'isoformat') else completed_at
    return digest(['proposal', PROPOSAL_DIGEST_VERSION, job_id, fingerprint, stamp, content.get('digest')])


def page_identity(proposal, phase, diagnostic_index, shift_id):
    from packages.domain.input_manifest import digest
    return None if proposal is None else digest([proposal, phase, diagnostic_index, shift_id])


def row_proposal_identity(job):
    """The identity of the result projection loaded on this row, read in the statement that loaded what is shown."""
    return proposal_identity(job.id, job.input_fingerprint, job.completed_at,
                             (job.result_summary or {}).get(PROPOSAL_DIGEST))


def require_reviewed(db, job, reviewed):
    """Refuse a preview or Apply of a run whose result changed after its review.

    The identity is recomputed from the stored result itself and must also match the projection reviewers read, so a
    stale or missing projection fails closed. A result with a ranked turn order needs the reviewed identity: omitting
    it never skips the check.
    """
    strict = 'ranked_turns' in ((job.result or {}).get('validation') or {})
    require(reviewed is not None or not strict, 'PROPOSAL_REVIEW_REQUIRED',
            'Review the current proposal before applying it.', 409)
    if reviewed is None:
        return
    actual = proposal_identity(job.id, job.input_fingerprint, job.completed_at, proposal_content_digest(job.result))
    require(actual is not None and reviewed == actual == row_proposal_identity(job), 'PROPOSAL_CHANGED',
            'This proposal changed after it was reviewed. Review the current proposal before applying it.', 409)


def ranked_turn_page(db, job, *, offset, limit):
    """One page of a run's ranked turn rows with the identity of the result they come from.

    One statement returns the requested rows, how many rows the report has and the identity, so a replaced result
    cannot mix with them. The database extracts only that page (never every row, the frozen input or the rest of the
    result) and its top-level ORDER BY sets report order on every backend, with no reliance on aggregate input order.
    A report without rows has none; a row list or row that is not the stored shape (including a row object whose fields
    do not match the row schema) is refused, never shown or read as missing.
    """
    path = ('validation', 'ranked_turns', 'rows')
    if db.bind.dialect.name == 'sqlite':
        json_path = '$.' + '.'.join(path)
        kind = func.json_type(m.Job.result, json_path)
        entries = func.json_each(m.Job.result, json_path).table_valued('key', 'type', column('value', JSON))
        row, row_kind, ordinal, first = entries.c.value, entries.c['type'], cast(entries.c.key, Integer), 0
        total = case((kind == 'array', func.json_array_length(m.Job.result, json_path)), else_=0)
    else:
        found = m.Job.result[path]
        kind = func.json_typeof(found)
        rows = case((kind == 'array', found), else_=literal([], JSON))
        entries = func.json_array_elements(rows).table_valued(
            column('row', JSON), with_ordinality='ordinal').render_derived()
        row, ordinal, first = entries.c.row, entries.c.ordinal, 1
        row_kind = func.json_typeof(row)
        total = func.json_array_length(rows)
    # A position past the largest signed 64-bit parameter is past every row either database can store: it is an empty
    # page, read without binding the position.
    window = (and_(ordinal >= offset + first, ordinal < offset + limit + first)
              if offset + limit + first <= SIGNED_BIGINT_MAX else false())
    # Only object rows are decoded; any other value stays in the database and refuses the page.
    page = (select(case((row_kind == 'object', row)).label('row'), row_kind.label('row_kind'), ordinal.label('ordinal'))
            .select_from(m.Job).join(entries, true()).where(m.Job.id == job.id, kind == 'array', window)
            .order_by(ordinal).limit(limit).subquery('ranked_page'))
    meta = select(total.label('total'), kind.label('kind'), m.Job.input_fingerprint, m.Job.completed_at,
                  m.Job.result_summary[PROPOSAL_DIGEST].label('content')).where(m.Job.id == job.id).subquery('ranked_meta')
    loaded = db.execute(select(meta, page.c.row, page.c.row_kind, page.c.ordinal).select_from(meta)
                        .outerjoin(page, true()).order_by(page.c.ordinal)).all()
    # The run went away after it was scoped: the same answer as a run that was never there.
    require(bool(loaded), 'NOT_FOUND', 'Record not found', 404)
    head, shown = loaded[0], [entry for entry in loaded if entry.ordinal is not None]
    rows = [entry.row for entry in shown]
    readable = head.kind in (None, 'array') and all(entry.row_kind == 'object' for entry in shown)
    if readable:
        # An object row with a missing, extra or malformed field (nested ones too) is refused here, never left to
        # reply validation, whose error would carry the stored values into the logs. The refusal is raised outside
        # this handler, so it carries no chained validation error either.
        try:
            RANKED_ROWS.validate_python(rows)
        except ValidationError:
            readable = False
    require(readable, 'RANKED_TURNS_UNREADABLE', 'The turn order rows could not be read', 500)
    return {'rows': rows, 'total': head.total or 0, 'offset': offset, 'limit': limit,
            'proposal_identity': proposal_identity(job.id, head.input_fingerprint, head.completed_at, head.content)}


def evidence_page(db, job, *, phase, diagnostic_index, shift_id, offset, limit):
    path = ['checks', phase] if phase else []
    diagnostics = [*path, 'diagnostics']
    rows = [*diagnostics, diagnostic_index, 'candidates'] if diagnostic_index is not None else [*path, 'candidate_evidence']
    group = [*diagnostics, diagnostic_index] if diagnostic_index is not None else [*path, 'candidate_evidence']
    stats_path = [*group, *(['shifts', shift_id] if shift_id else ['all'])]
    top_level = job.kind == 'generation' and phase is None and diagnostic_index is None
    version = (m.Job.id == job.id, m.Job.revision == job.revision, m.Job.attempts == job.attempts)

    def matching_row(query):
        row = db.execute(query).one_or_none()
        require(row is not None, 'EVIDENCE_CHANGED', 'This run changed. Reload its explanation', 409)
        return row

    raw = proposal = None
    if job.read_metadata is None:
        # The legacy payload, its projection and its identity come from one statement, never a second read.
        loaded = matching_row(select(m.Job.result, m.Job.result_summary, m.Job.input_fingerprint, m.Job.completed_at)
                              .where(*version))
        raw = loaded.result or {}
        projected = (loaded.result_summary or {}).get(PROPOSAL_DIGEST)
        # A projection that no longer digests the payload shown identifies nothing.
        proposal = proposal_identity(job.id, loaded.input_fingerprint, loaded.completed_at, projected
                                     if projected == proposal_content_digest(raw) else None)
    if job.kind == 'generation' and raw is not None and (not valid_result_shape(raw) or unvalidated_checkpoint(raw)):
        raw = {}
    if raw is not None and not (top_level and CANDIDATE_EVIDENCE_REF in raw):
        # Legacy null projections page the same loaded payload their counts came from, without a second read.
        source = (job_result_projection(job.kind, raw) or {}).get('evidence', {})
        for key in path:
            source = source.get(key, {})
            raw = raw.get(key, {})
        count = len(source.get('diagnostics', []))
        value = ((source.get('diagnostics') or [])[diagnostic_index]
                 if diagnostic_index is not None and diagnostic_index < count
                 else source.get('candidate_evidence', {}))
        stats = value.get('shifts', {}).get(shift_id) if shift_id else value.get('all')
        candidates = ((raw.get('diagnostics') or [])[diagnostic_index].get('candidates', [])
                      if diagnostic_index is not None and diagnostic_index < count else raw.get('candidate_evidence', []))
        if shift_id:
            candidates = [row for row in candidates if row.get('shift_id', value.get('shift_id')) == shift_id]
        return {**(stats or {'total': 0, 'eligible': 0, 'reasons': {}}),
                'candidates': candidates[offset:offset + limit], 'diagnostic_count': count,
                'proposal_identity': proposal, 'identity': page_identity(proposal, phase, diagnostic_index, shift_id)}
    sqlite, joins = db.bind.dialect.name == 'sqlite', []
    # PostgreSQL parses the summary, the size of the whole result, once for its two keys instead of once for each path.
    kept = None if sqlite else json_fields(db, m.Job.result_summary, ('evidence', PROPOSAL_DIGEST), joins)

    def summary_value(key, *path):
        if sqlite:
            return m.Job.result_summary[(key, *path)] if path else m.Job.result_summary[key]
        return kept[key][path] if path else kept[key]

    stats = summary_value('evidence', *stats_path)
    fallback = summary_value('evidence', *group, 'shift_id').as_string() if diagnostic_index is not None else literal(None)

    def array(value):
        kind = func.json_type(value) if sqlite else func.json_typeof(value)
        return case((kind == 'array', value), else_=literal([], JSON))

    count = (func.json_array_length(array(summary_value('evidence', *diagnostics)))
             if diagnostic_index is not None else literal(0))
    # The same statement picks the format and reads its rows, including during worker completion.
    reference = m.Job.result[CANDIDATE_EVIDENCE_REF] if top_level else literal(None, JSON)
    summary = select(stats.label('stats'), fallback.label('evidence_shift'), count.label('diagnostic_count'),
                     reference.label('reference'), unvalidated_checkpoint_column(db).label('unvalidated'),
                     m.Job.input_fingerprint.label('fingerprint'), m.Job.completed_at.label('completed_at'),
                     summary_value(PROPOSAL_DIGEST).label('content'),
                     summary_value('evidence', CANDIDATE_EVIDENCE_REF).label('projected_reference'))
    summary = summary.select_from(m.Job)
    for part in joins:
        summary = summary.join(part, true())
    summary = summary.where(*version).cte('metadata')
    result = func.coalesce(completed_feasibility_payload(), m.Job.result) if phase else m.Job.result
    if sqlite:
        # json_each returns bare strings for scalar entries. Keep the ordinal and
        # reject the page below instead of passing unquoted text to json_extract.
        entries = func.json_each(array(result[tuple(rows)])).table_valued('key', 'type', column('value', JSON))
        candidate = case((entries.c.type == 'object', entries.c.value), else_=literal(None, JSON))
        ordinal, first = cast(entries.c.key, Integer), 0
        candidate_shift = case((func.json_type(candidate, '$.shift_id').is_(None), summary.c.evidence_shift),
                               else_=func.json_extract(candidate, '$.shift_id'))
    else:
        entries = func.json_array_elements(array(result[tuple(rows)])).table_valued(
            column('candidate', JSON), with_ordinality='ordinal').render_derived()
        candidate, ordinal, first = entries.c.candidate, entries.c.ordinal, 1
        candidate_shift = case((func.json_typeof(candidate['shift_id']).is_(None), summary.c.evidence_shift),
                               else_=candidate['shift_id'].as_string())
    page = select(candidate.label('candidate'), ordinal.label('ordinal')).select_from(m.Job).join(entries, true()).join(
        summary, true()).where(*version)
    if shift_id:
        page = page.where(candidate_shift == shift_id).offset(offset)
    else:
        page = page.where(ordinal >= offset + first, ordinal < offset + limit + first)

    def page_payload(page):
        page = page.limit(limit).subquery()
        aggregate = (func.json_group_array(func.json(page.c.candidate)) if sqlite
                     else func.coalesce(func.json_agg(aggregate_order_by(page.c.candidate, page.c.ordinal)),
                                        literal([], JSON)))
        return select(type_coerce(aggregate, JSON)).select_from(page).scalar_subquery()

    candidates = page_payload(page.order_by(ordinal))
    artifact_present = literal(True)
    if top_level:
        evidence = m.JobCandidateEvidence
        saved = select(evidence.payload.label('candidate'), evidence.ordinal).where(evidence.job_id == job.id)
        if shift_id:
            saved = saved.where(evidence.shift_id == shift_id).offset(offset)
        else:
            saved = saved.where(evidence.ordinal >= offset)
        external = summary.c.reference['version'].as_string().is_not(None)
        candidates = case((external, page_payload(saved.order_by(evidence.ordinal))), else_=candidates)
        first_row = select(evidence.ordinal).where(evidence.job_id == job.id, evidence.ordinal == 0).exists()
        artifact_present = case((external, first_row), else_=artifact_present)
    # Counts, diagnostic context and candidate rows share one PostgreSQL READ COMMITTED statement snapshot.
    stats, count, reference, candidates, artifact_present, unvalidated, *identity, projected_reference = matching_row(select(
        summary.c.stats, summary.c.diagnostic_count, summary.c.reference,
        type_coerce(candidates, JSON), artifact_present, summary.c.unvalidated, summary.c.fingerprint,
        summary.c.completed_at, summary.c.content, summary.c.projected_reference))
    # Rows, counts and identity come from one statement, so a replaced result cannot mix with them. The counts and
    # identity are projections: rows from any other artifact than the one they describe are refused, even at equal count.
    require(not top_level or projected_reference == reference, 'EVIDENCE_NOT_FOUND',
            'This explanation is unavailable', 404)
    proposal = proposal_identity(job.id, *identity)
    identities = {'proposal_identity': proposal, 'identity': page_identity(proposal, phase, diagnostic_index, shift_id)}
    if unvalidated:
        return {'total': 0, 'eligible': 0, 'reasons': {}, 'candidates': [], 'diagnostic_count': 0, **identities}
    stats = stats or {'total': 0, 'eligible': 0, 'reasons': {}}
    require(valid_candidate_rows(candidates) and isinstance(stats, dict) and type(stats.get('total')) is int
            and len(candidates) == min(limit, max(0, stats['total'] - offset)),
            'EVIDENCE_NOT_FOUND', 'This explanation is unavailable', 404)
    if reference is not None:
        row_count = candidate_evidence_count(reference)
        require(row_count is not None and (row_count == 0 or artifact_present)
                and (shift_id is not None or stats['total'] == row_count),
                'EVIDENCE_NOT_FOUND', 'This explanation is unavailable', 404)
    return {**stats, 'candidates': candidates, 'diagnostic_count': count or 0, **identities}


def reconciliation_page(db, job_id, section, offset, limit):
    """Validate the whole receipt before selecting a page from that same snapshot."""
    from sqlalchemy.orm import load_only
    rows = db.execute(select(m.Job, result_state_column(db), reconciliation_column()).where(
        m.Job.id == job_id, m.Job.kind == 'generation').options(
            load_only(m.Job.id, m.Job.kind, m.Job.department_id, m.Job.input_fingerprint, m.Job.read_metadata)))
    receipt = retained_reconciliations(db, rows).get(job_id)
    if receipt is None:
        return None, 0, []
    rows = receipt.get(section, [])
    return receipt['id'], len(rows), rows[offset:offset + limit]
