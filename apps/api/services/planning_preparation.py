"""Rolled-back planning preparation; only exact current evidence may replay under the writer lock."""
import pickle
from copy import deepcopy
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import event, func, select
from apps.api import models as m
from apps.api.errors import Problem, require
from apps.api.serialization import record
from apps.api.snapshots import snapshot_hash
from packages.domain.input_manifest import manifest
from packages.domain.time import aware

# These handlers have no external side effects; their database preparation always rolls back.
KINDS = {'workspace.create', 'workspace.context', 'workspace.rule_adjust', 'workspace.target_override', 'workspace.undo', 'workspace.redo',
         'workspace.publish', 'shift.create', 'shift.update', 'shift.action', 'shift.copy',
         'draft.move', 'draft.swap', 'series.expand', 'series.reconcile',
         'workspace.merge.preview', 'workspace.merge.apply',
         'publication.change', 'publication.change.undo', 'publication.changes.submit'}
# Prepared checks and snapshots for these commands are restored outside the writer so replay avoids copying under the lock.
RESTORED_REPLAY_KINDS = frozenset({'shift.create', 'shift.update', 'shift.action', 'workspace.create'})
# Draft shift commands whose stale external dependencies trigger a bounded re-prepare (conflict 409 on cap, never 503).
REPREPARABLE_KINDS = frozenset({'shift.create', 'shift.update', 'shift.action'})
MAX_PREPARE_RETRIES = 3


def command_id(db):
    state = db.info.get('_planning_preparation') if db is not None else None
    if state is None:
        return m.uid()
    state['next_id'] += 1
    return str(uuid5(NAMESPACE_URL, state['seed'] + ':' + str(state['next_id'])))


def command_time(db):
    state = db.info.get('_planning_preparation') if db is not None else None
    return state['at'] if state else m.now()


def bind(db, plan, *, replay=False):
    db.info['_planning_preparation'] = {**plan, 'snapshots': plan.setdefault('snapshots', {}),
                                       'inputs': plan.setdefault('inputs', {}),
                                       'input_tokens': plan.setdefault('input_tokens', {}),
                                       'validation_baselines': plan.setdefault('validation_baselines', {}),
                                       'prepared_snapshots': plan.setdefault('prepared_snapshots', {}),
                                       'prepared_content': plan.setdefault('prepared_content', {}),
                                       'write_boundary': plan.setdefault('write_boundary', {}),
                                       'summary_cache': plan.setdefault('summary_cache', {}),
                                       'next_snapshot': 0,
                                       'pending_checks': [], 'next_id': 0, 'next_check': 0, 'replay': replay}
    def assign_id(_db, row):
        if isinstance(row, m.Workspace) and row.id is None:
            row.id = command_id(db)
    event.listen(db, 'after_attach', assign_id)


def restore_replay(plan, within_deadline=lambda: None):
    # A replay attempt owns each restored graph. If the transaction retries,
    # consumed entries fall back to the original detached bytes. No restoration
    # starts once ``within_deadline`` refuses.
    def restored(entries):
        values = {}
        for index, data in entries:
            within_deadline()
            values[index] = pickle.loads(data)
        return values

    plan['restored_content'] = restored((index, entry[1]) for index, entry in plan.get('prepared_content', {}).items())
    plan['restored_snapshots'] = restored((index, entry[1]) for index, entry in plan.get('prepared_snapshots', {}).items())
    plan['restored_checks'] = restored((index, result) for index, (_, result) in enumerate(plan['checks']))


def workspace_content_stamp(db, workspace):
    """Lightweight relational stamp proving workspace_content(db, workspace) is unchanged."""
    S, A, SS = m.Shift, m.Assignment, m.ShiftService
    shift_count, shift_rev_sum, shift_rev_max = db.execute(
        select(
            func.count(S.id),
            func.coalesce(func.sum(S.revision), 0),
            func.coalesce(func.max(S.revision), 0),
        ).where(S.workspace_id == workspace.id)
    ).one()
    assign_count, assign_rev_sum = db.execute(
        select(
            func.count(A.id),
            func.coalesce(func.sum(A.revision), 0),
        ).join(S, S.id == A.shift_id).where(S.workspace_id == workspace.id)
    ).one()
    service_count = db.scalar(
        select(func.count()).select_from(SS).join(S, S.id == SS.shift_id).where(S.workspace_id == workspace.id)
    ) or 0
    return snapshot_hash({
        'workspace': {**record(workspace, exclude=('validation', 'submitted_fingerprint')),
                      'input_entries': workspace.input_entries},
        'shifts': [int(shift_count), int(shift_rev_sum), int(shift_rev_max)],
        'assignments': [int(assign_count), int(assign_rev_sum)],
        'services': int(service_count),
    })


def other_rota_duties_stamp(db, organisation_id, workspace_id, person_ids, lo, hi):
    """Bounded relational stamp of every other active rota's duties for ``person_ids`` in ``[lo, hi]``."""
    ids = sorted({pid for pid in (person_ids or ()) if pid})
    if not ids:
        return ()
    A, S, W, D = m.Assignment, m.Shift, m.Workspace, m.Department
    rows = db.execute(
        select(
            W.id, W.status, W.revision, W.content_revision,
            S.id, S.revision, S.start, S.end, S.cancelled,
            A.id, A.revision, A.person_id, A.start, A.end,
        )
        .join(S, S.id == A.shift_id)
        .join(W, W.id == S.workspace_id)
        .join(D, D.id == W.department_id)
        .where(
            D.organisation_id == organisation_id,
            W.id != workspace_id,
            W.archived_at.is_(None),
            A.person_id.in_(ids),
            S.start < hi,
            S.end > lo,
        )
        .order_by(W.id, S.id, A.id)
    ).all()
    return tuple(
        (wid, status, wrev, crev, sid, srev, aware(sstart).isoformat(), aware(send).isoformat(),
         bool(cancelled), aid, arev, pid, aware(astart).isoformat(), aware(aend).isoformat())
        for wid, status, wrev, crev, sid, srev, sstart, send, cancelled, aid, arev, pid, astart, aend in rows
    )


def _actor_stamp(actor):
    return (actor.identity_id, actor.department_id, actor.organisation_id,
            tuple(sorted(actor.roles)), actor.person_id)


def _workspace_state_stamp(workspace):
    return (workspace.status, workspace.archived_at, workspace.base_publication_id,
            workspace.replaces_publication_id, workspace.context_draft_id, workspace.access_version_id)


def capture_write_boundary(db, actor, workspace, *, affected_people=(), content_stamp=None):
    """Capture every dependency of a prepared draft edit before any trial write."""
    state = db.info.get('_planning_preparation')
    if state is None or state['replay'] or state.get('kind') not in REPREPARABLE_KINDS:
        return
    if state['write_boundary']:
        return
    from apps.api import snapshots
    from packages.domain.duty_runs import MAX_CONTEXT_PADDING_DAYS
    org = db.get(m.Organisation, actor.organisation_id)
    lo, hi = snapshots.snapshot_window(workspace, org.timezone, padding_days=MAX_CONTEXT_PADDING_DAYS)
    people = sorted({pid for pid in (affected_people or ()) if pid})
    state['write_boundary'].update({
        'workspace_id': workspace.id,
        'actor': _actor_stamp(actor),
        'workspace_revision': workspace.revision,
        'workspace_content_revision': workspace.content_revision,
        'workspace_state': _workspace_state_stamp(workspace),
        'content_stamp': content_stamp if content_stamp is not None else workspace_content_stamp(db, workspace),
        'source_stamp': snapshots.preparation_stamp(db, workspace),
        'affected_people': people,
        'overlap_window': (lo, hi),
        'other_rota_duties': other_rota_duties_stamp(db, actor.organisation_id, workspace.id, people, lo, hi),
        'assignment_reply': bool(db.info.get('_assignment_reply')),
    })


def verify_write_boundary(db, actor, workspace, *, content_stamp=None):
    """Strictly verify at the write boundary that every dependency of the prepared plan is unchanged.

    - Same-workspace revision change raises 409 STALE_REVISION.
    - Same-workspace content change raises 409 STALE_INPUTS (no re-prepare).
    - Any external input, rule, availability, baseline, event, actor, or cross-rota duty change
      raises PreparedInputsStale so the command bus discards the stale plan and re-prepares.
    """
    state = db.info.get('_planning_preparation')
    if state is None or not state['replay'] or state.get('kind') not in REPREPARABLE_KINDS:
        return
    boundary = state.get('write_boundary')
    if not boundary:
        return
    if boundary['workspace_id'] != workspace.id or boundary['workspace_revision'] != workspace.revision:
        raise Problem(409, 'STALE_REVISION', 'The rota changed; refresh and apply your edit again',
                      {'current_revision': workspace.revision, 'recoverable': True})
    current_content = content_stamp if content_stamp is not None else workspace_content_stamp(db, workspace)
    db.info['_last_workspace_content_stamp'] = (workspace.id, workspace.revision, workspace.content_revision, current_content)
    if (boundary['workspace_content_revision'] != workspace.content_revision
            or boundary['content_stamp'] != current_content):
        raise Problem(409, 'STALE_INPUTS',
                      'The rota or its scheduling inputs changed during preparation; refresh and apply the edit again',
                      {'recoverable': True})
    from apps.api import snapshots
    if (boundary['actor'] != _actor_stamp(actor)
            or boundary['workspace_state'] != _workspace_state_stamp(workspace)
            or boundary['assignment_reply'] != bool(db.info.get('_assignment_reply'))):
        raise PreparedInputsStale()
    current_source_stamp = snapshots.preparation_stamp(db, workspace)
    if current_source_stamp != boundary['source_stamp']:
        raise PreparedInputsStale()
    for entry in state.get('prepared_snapshots', {}).values():
        if not snapshots.prepared_event_currency_matches(db, entry[2]):
            raise PreparedInputsStale()
    if boundary['affected_people']:
        current_duties = other_rota_duties_stamp(
            db, actor.organisation_id, workspace.id, boundary['affected_people'], *boundary['overlap_window'])
        if current_duties != boundary['other_rota_duties']:
            raise PreparedInputsStale()
    db.info['_verified_write_boundary'] = workspace.id


def prepared_workspace_content(db, workspace):
    """Load workspace_content once in preparation; replay reuses the pre-restored graph after SQL stamp check."""
    from apps.api import snapshots
    state = db.info.get('_planning_preparation')
    if state is None or state.get('kind') not in REPREPARABLE_KINDS or db.info.get('_planner_preview'):
        return snapshots.workspace_content(db, workspace)
    last = db.info.get('_last_workspace_content_stamp')
    if last is not None and last[:3] == (workspace.id, workspace.revision, workspace.content_revision):
        stamp = last[3]
    else:
        stamp = workspace_content_stamp(db, workspace)
        db.info['_last_workspace_content_stamp'] = (workspace.id, workspace.revision, workspace.content_revision, stamp)
    cached = state['prepared_content'].get(0)
    if state['replay']:
        require(cached is not None and cached[0] == stamp, 'STALE_INPUTS',
                'The rota or its scheduling inputs changed during preparation; refresh and apply the edit again', 409,
                {'recoverable': True})
        restored = state.get('restored_content') or {}
        if 0 in restored:
            value = restored.pop(0)
            db.info['_prepared_content_shifts'] = value['shifts']
            return value
        within_budget(db)
        value = pickle.loads(cached[1])
        within_budget(db)
        db.info['_prepared_content_shifts'] = value['shifts']
        return value
    if cached is not None and cached[0] == stamp:
        within_budget(db)
        value = pickle.loads(cached[1])
        db.info['_prepared_content_shifts'] = value['shifts']
        return value
    content = snapshots.workspace_content(db, workspace)
    within_budget(db)
    serialized = pickle.dumps(content, protocol=pickle.HIGHEST_PROTOCOL)
    within_budget(db)
    state['prepared_content'][0] = (stamp, serialized)
    db.info['_prepared_content_shifts'] = content['shifts']
    return content


def may_stage(command):
    """Whether ``command`` can prepare its checks before its save, so one deadline covers it from admission.

    Read before authentication, so it never refuses: an approval whose decisions the schema rejects is not staged,
    and the handler refuses it in order, after authentication. Decisions and a merge's ``background`` count as the
    handler's schema reads them (``"false"`` and ``0`` are false), so a merge that runs in the request is staged."""
    from pydantic import ValidationError
    from packages.contracts import schemas as s
    schema = {'workspace.approve': s.ReviewDecisionInput, 'workspace.merge.preview': s.WorkspaceMergePreviewInput,
              'workspace.merge.apply': s.WorkspaceMergeApplyInput}.get(command.kind)
    if schema is not None:
        try:
            value = schema.model_validate(command.payload)
        except ValidationError:
            return False
        if command.kind != 'workspace.approve':
            return not value.background  # a background merge only queues its job; the worker checks it
        # Only rejected review items change the rota; the writer still needs the approval's completed check.
        return bool(value.rejected_review_item_ids or any(not decision.accept for decision in value.decisions))
    return command.kind in KINDS and command.kind != 'workspace.publish'


def write_deadline(engine):
    """One request's monotonic deadline, shared by its preparation passes, checks and final write."""
    from apps.api import db as database
    from apps.api.settings import Settings
    settings = engine.get_execution_options().get('rota_write_settings') or Settings()
    return database.time.monotonic() + settings.command_write_budget_ms / 1000


def preview_pass(engine, operation, *, deadline, context=None):
    """Run one rolled-back pass of a synchronous preview under the request's ``deadline``.

    PostgreSQL reads one snapshot per pass and takes row locks only, never the instance writer. Each statement keeps
    the configured lock limit, or the time left before ``deadline`` if that is shorter. A pass refused at the lock
    limit, which saved nothing, raises ``TrialLockBusy``: ``prepare_then_replay`` then starts a fresh pass, in a new
    transaction on a fresh snapshot, while time is left. Its checks are keyed by their inputs, so a pass that sees a
    changed rota refuses as stale instead of reusing them. Other errors are not retried.
    SQLite takes its single writer for each short pass, waiting for it within ``deadline``."""
    from apps.api.db import retry_write
    if engine.dialect.name != 'postgresql':
        return retry_write(engine, operation, attempts=1, deadline=deadline, context=context)
    from sqlalchemy.exc import OperationalError
    trial = engine.execution_options(isolation_level='REPEATABLE READ')

    def bounded(db):
        try:
            return operation(db)
        except OperationalError as error:
            if getattr(error.orig, 'sqlstate', None) == '55P03':
                raise TrialLockBusy() from error
            raise

    return retry_write(trial, bounded, attempts=1, deadline=deadline, serialize=False, context=context)


def prepare_then_replay(kind, attempt, *, deadline=None, restarts=3):
    """Compute each check between rolled-back attempts, then replay the checks in one short attempt.

    ``attempt(plan, replay)`` runs one transaction that rolls back its trial writes. It ends before any
    check computes, so no row or writer lock waits on a check. A pass refused at its lock limit
    (``TrialLockBusy``) starts again as it was. A serialization failure or deadlock restarts with fresh
    evidence; once ``restarts`` are used, or ``deadline`` passes, the request times out. No pass, check,
    restoration or serialization of a computed check starts after ``deadline``."""
    from apps.api.db import DatabaseWriteTimeout, _remaining
    from sqlalchemy.exc import OperationalError

    def within_deadline():
        if deadline is not None:
            _remaining(deadline)

    def run(plan, replay):
        while True:
            within_deadline()
            if replay and kind in RESTORED_REPLAY_KINDS:
                # Each replay pass owns the graphs it consumes; restore them before, never inside, its transaction.
                restore_replay(plan, within_deadline)
                within_deadline()  # restoring took time; the pass itself still starts before the deadline
            try:
                return attempt(plan, replay)
            except TrialLockBusy:
                continue

    for restart in range(restarts):
        plan = {'seed': m.uid(), 'at': m.now(), 'checks': [], 'kind': kind}
        try:
            while True:
                try:
                    run(plan, False)
                    break
                except ComputePreparation as pending:
                    for key, compute in [*pending.pending, (pending.key, pending.compute)]:
                        within_deadline()
                        computed = compute()
                        within_deadline()  # a check that outlasted the deadline is not serialized or kept
                        plan['checks'].append((key, pickle.dumps(computed, protocol=pickle.HIGHEST_PROTOCOL)
                                               if kind in RESTORED_REPLAY_KINDS else computed))
                    if pending.final:
                        break
                except RollbackPreparation:
                    break
            return run(plan, True)
        except OperationalError as error:
            if getattr(error.orig, 'sqlstate', None) not in {'40001', '40P01'}:
                raise
            if restart + 1 == restarts:
                raise DatabaseWriteTimeout() from None


def command_compute(db, kind, data, compute, *, options=None, final=False, input_token=None, defer=False,
                    refresh_on_replay=False):
    state = db.info.get('_planning_preparation')
    if state is None:
        return compute()
    partial = data.get('_partial')
    key = snapshot_hash({'kind': kind, 'manifest': input_token or manifest(data)['token'], 'focus': sorted(data['focus_ids']),
        'options': options, 'quota_subjects': sorted(data['quota_subjects']) if 'quota_subjects' in data else None,
        'partial': {**{k: sorted(partial[k]) for k in ('shifts', 'people')},
                    'complete': partial.get('complete'), 'previous': partial.get('previous')} if partial else None})
    index = state['next_check']
    state['next_check'] += 1
    if index == len(state['checks']) + len(state['pending_checks']) and not state['replay']:
        if defer:
            state['pending_checks'].append((key, compute))
            return None
        raise ComputePreparation(key, compute, final=final, pending=state['pending_checks'])
    current = index < len(state['checks']) and key == state['checks'][index][0]
    if state['replay'] and refresh_on_replay and not current:
        return compute()
    if state['replay'] and not current and state.get('kind') in REPREPARABLE_KINDS and not db.info.get('_planner_preview'):
        boundary = state.get('write_boundary')
        if boundary is not None:
            raise PreparedInputsStale()
    require(current, 'STALE_INPUTS',
            'The rota or its scheduling inputs changed during preparation; refresh and apply the edit again', 409,
            {'recoverable': True})
    computed = state['checks'][index][1]
    if state.get('kind') in RESTORED_REPLAY_KINDS:
        restored = state.get('restored_checks') or {}
        if index in restored:
            return restored.pop(index)
        # A retried replay finds this graph consumed by the attempt before it: deserialize it again only while the
        # request has time left, and never keep one that finished after it.
        within_budget(db)
        value = pickle.loads(computed)
        within_budget(db)
        return value
    return deepcopy(computed)


def within_budget(db):
    """Refuse as a timeout once the request deadline of ``db``'s transaction has passed; nothing without one."""
    if (check := db.info.get('_check_budget')) is not None:
        check()


def command_evaluate(db, data, **kwargs):
    from . import planning
    if check := db.info.get('_check_budget'):
        data = {**data, '_check_budget': check}
    return command_compute(db, 'validation', data, lambda: planning.evaluate(data, **kwargs), options=kwargs)


class ComputePreparation(Exception):
    planned_rollback = True

    def __init__(self, key, compute, *, final=False, pending=()):
        self.key, self.compute, self.final, self.pending = key, compute, final, pending


class RollbackPreparation(Exception):
    planned_rollback = True


class TrialLockBusy(Exception):
    """A rolled-back preview pass reached its lock limit; it wrote nothing, so a fresh pass may follow."""


class PreparedInputsStale(Exception):
    """External scheduling/availability inputs or cross-rota duties changed between preparation and write."""
    planned_rollback = True
