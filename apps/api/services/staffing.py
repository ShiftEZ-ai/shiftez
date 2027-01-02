"""Bounded coordinator decision support; never authority, assignment or consent."""

import copy
import json
import math
from collections import OrderedDict, defaultdict
from contextlib import contextmanager
from hashlib import sha256
from sys import getsizeof
from threading import Lock
from weakref import ref
from packages.domain.recurrence import inactive
from packages.domain import leadership
import uuid
from sqlalchemy import String, case, cast, func, literal, or_, select, union_all
from sqlalchemy.orm import defer
from apps.api import models as m
from apps.api.auth import require_role
from apps.api.errors import require
from apps.api.snapshots import (cheap_fingerprints, context_draft_hint, currency_match, domain_snapshot, fingerprints,
                                 hint_with_event_local_date, holds_escaped_nul, occurrences_unchanged_since,
                                 preparation_stamp, snapshot_hash)
from packages.contracts import schemas as s
from packages.domain.solver_summary import REASON_KIND  # reason tags shared with the auto-schedule summary
from packages.domain.assignment_override import assignment_override_allowed
from packages.domain.candidate_evidence import (
    candidate_finding_key as _candidate_finding_key,
    candidate_status,
    new_candidate_findings as _new_candidate_findings,
    quota_finding as _quota_finding,
    quotas_complete as _quotas_complete,
    standalone_balance_finding as _standalone_balance_finding,
    unresolved_quota_finding as _unresolved_quota_finding,
    with_unresolved_quotas as _with_unresolved_quotas,
)
from packages.domain.conditions import counting_key, counting_views, policy_rule_ids, reported_rule_id
from packages.domain.fix_list_facts import candidate_reason_short
from packages.domain.participation import depends_on, hand_over
from packages.domain.validation import evaluate, finding_observations, prepare_assignment_trials
from packages.domain.validation_scope import edit_scope, reason_peers
from .common import scoped, expected
from .planner_tools import PLANNER_ROLES, assignment_stamp, assignment_stamp_available

MAX_SCOPE_SHIFTS = 1000
MAX_DIRECTORY_MATCHES = 10000
MAX_FINDINGS = 100
MAX_CANDIDATE_REASONS = 100  # advice only: a reason that blocks is never cut
FILL_OPTIONS_JOB_KIND = 'fill_options'
# Retained-memory budget calibrated against tracemalloc across shift-heavy and people-heavy drafts
# (e.g. 532s/150p ~11.4 MiB idx + ~9.4 MiB why; 5,000s/260p ~46.4 MiB idx + ~54.3 MiB why;
# 5,900s/500p/3-seat ~62.9 MiB idx + ~74.3 MiB why; 500s/1,500p ~21.0 MiB idx + ~30.1 MiB why).
# Weighting by shifts, participants, people, and supporting rows caps worst-case retained RAM
# across staffing + Why source + Why result well below 136 MiB (< 4.5% of a 3 GiB container).
STAFFING_INDEX_CACHE_LIMIT = 4
STAFFING_INDEX_CACHE_MAX_BYTES = 64 * 1024 * 1024
_STAFFING_INDEX_CACHE: OrderedDict = OrderedDict()
_STAFFING_INDEX_LOCK = Lock()


class _EngineRef:
    """Deepcopy-safe weak reference wrapper for SQLAlchemy Engine/Pool cache keys."""
    __slots__ = ('_ref',)

    def __init__(self, target):
        self._ref = ref(target)

    def __call__(self):
        return self._ref()

    def __hash__(self):
        return hash(self._ref)

    def __eq__(self, other):
        return isinstance(other, _EngineRef) and self._ref == other._ref

    def __deepcopy__(self, memo):
        return self


def _unwrap_engine(eng):
    """Unwrap SQLAlchemy OptionEngine wrappers (e.g. engine.execution_options(...)) to the pooled root Engine."""
    while getattr(eng, '_proxied', None) is not None:
        eng = eng._proxied
    return eng


def _root_engine(db):
    return _unwrap_engine(db.get_bind().engine)


def _engine_refs(db):
    """Return weak refs to (root_engine, current_pool) so OptionEngine hits and dispose() invalidates."""
    root = _root_engine(db)
    return _EngineRef(root), _EngineRef(root.pool)


def _lru_get(cache, key):
    value = cache.get(key)
    if value is not None and isinstance(cache, OrderedDict):
        cache.move_to_end(key)
    return value


def _lru_set(cache, key, value, limit, *, max_weight=None, weight_fn=None):
    if max_weight is not None and weight_fn is not None and weight_fn(value) > max_weight:
        cache.pop(key, None)
        return
    cache[key] = value
    if isinstance(cache, OrderedDict):
        cache.move_to_end(key)
        while len(cache) > limit:
            cache.popitem(last=False)
        if max_weight is not None and weight_fn is not None:
            while len(cache) > 1 and sum(weight_fn(v) for v in cache.values()) > max_weight:
                cache.popitem(last=False)
    else:
        while len(cache) > limit:
            cache.pop(next(iter(cache)), None)
        if max_weight is not None and weight_fn is not None:
            while len(cache) > 1 and sum(weight_fn(v) for v in cache.values()) > max_weight:
                cache.pop(next(iter(cache)), None)


def best_order_key(week_hours, rota_hours, person_id, session_id):
    """Rank rounded weekly/rota hours, then a per-session stable shuffle of person ids."""
    return round(week_hours, 1), round(rota_hours, 1), sha256(f'{session_id}:{person_id}'.encode()).hexdigest()


def _placement_findings(shared, trial, unchanged):
    """What a placement adds: the trial's findings that no check without the candidate already holds. `shared` is the
    session baseline every candidate shares; only what it leaves is compared with `unchanged()`, the same check on the
    same sessions without the candidate, because a week's spread, pooled cover, work apart or lead turns can span the
    candidate's other duties. Both are fixed per candidate, so a verdict never depends on who was checked before."""
    new = _new_candidate_findings(shared, trial)
    if new:
        left = {(_candidate_finding_key(f), f['severity']) for f in _new_candidate_findings(unchanged(), trial)}
        new = [f for f in new if (_candidate_finding_key(f), f['severity']) in left]
    return new


def candidate_reasons(findings, refusal=None):
    """The reasons a person's row is sent with, and how many there are when advice is cut.

    What blocks comes before advice, each in the order it was found, and is never cut: whoever breaks a rule or asks
    for an exception reads every one first. `refusal` (no reason can admit it) leads."""
    ordered = sorted(findings, key=lambda finding: (finding is not refusal, finding['severity'] != 'error'))
    blocking = sum(finding['severity'] == 'error' for finding in ordered)
    kept = ordered[:max(MAX_CANDIDATE_REASONS, blocking)]
    return {'findings': kept, **({'findings_total': len(ordered)} if len(ordered) > len(kept) else {})}


def _resolves_target(check, resolution_keys):
    from packages.domain.feasibility import _comparison_parts

    for finding in finding_observations(check):
        key, _, _, missing_measure = _comparison_parts(finding)
        if key in resolution_keys:
            return False
        if missing_measure and finding['severity'] == 'error':
            return None
    return True


def _current_validation(workspace, source, options):
    """Return complete stored evidence only when its evaluator contract is current.

    Why/fill-options are read-only decision support.  A current rota check is
    already the authoritative result of the same validator, so repeating a
    full-rota evaluation here only adds latency.  Partial, stale, or legacy
    evidence deliberately falls back to the normal evaluator.
    """
    from .rota_summary import reusable_check
    check = getattr(workspace, 'validation', None)
    if not reusable_check(check, source.get('fingerprint'), options):
        return None
    if {row['shift_id'] for row in check.get('coverage', ())} != set(source.get('focus_ids', ())):
        return None
    return copy.deepcopy(check)


def _reusable_parts(check):
    """`check` when a seat trial can keep its findings about everyone else, else None.

    It needs the private index of those findings. Weekly rounds and ranked turns are proved on a complete rota only,
    so a trial never carries them and a check that does would count findings no trial can have."""
    return (check if check and isinstance(check.get('_person_parts'), dict) and isinstance(check.get('_session_parts'), list)
            and not check.get('weekly_rounds') and not check.get('ranked_turns') else None)


def _shallow_snapshot_copy(snapshot):
    copied = copy.copy(snapshot)
    if hasattr(snapshot, 'read_quality') and isinstance(snapshot.read_quality, dict):
        copied.read_quality = dict(snapshot.read_quality)
    return copied


def _estimate_snapshot_bytes(source, *, with_index: bool = False) -> int:
    """Conservative retained-memory estimate (bytes) across shifts, participants, people, and supporting rows."""
    shifts = source.get('shifts') or ()
    participants = sum(len(row.get('participants') or ()) for row in shifts)
    people = len(source.get('people') or ())
    supporting = (
        len(source.get('memberships') or ())
        + len(source.get('eligibilities') or ())
        + len(source.get('grants') or ())
        + len(source.get('availability') or ())
        + len(source.get('policies') or ())
        + len(source.get('rotations') or ())
        + len(source.get('events') or ())
        + len(source.get('scheduling_facts') or ())
        + len(source.get('wishes') or ())
    )
    has_manifest_sources = bool((source.get('input_manifest') or {}).get('sources'))
    base = (
        3_000_000
        + len(shifts) * 4_500
        + participants * 1_400
        + people * 2_500
        + supporting * 1_400
    )
    if has_manifest_sources:
        base = int(base * 1.45)
    if with_index:
        base += 2_000_000 + len(shifts) * 1_500 + participants * 600 + people * 800 + supporting * 300
    return base


def _estimate_why_result_bytes(result) -> int:
    """Conservative retained-memory estimate (bytes) for one cached Why response."""
    sessions = result.get('sessions') or ()
    rows = sum(len(session.get('rows') or ()) for session in sessions)
    findings = sum(len(row.get('findings') or ()) for session in sessions for row in (session.get('rows') or ()))
    return 65_536 + len(sessions) * 4_096 + rows * 2_048 + findings * 1_024


def _in_write_transaction(db) -> bool:
    """True when `db` is a write transaction or holds uncommitted/flushed writes that must never touch caches."""
    if db.new or db.dirty or db.deleted:
        return True
    if db.info.get('_snapshot_input_revisions'):
        return True
    if getattr(db, 'in_nested_transaction', None) and db.in_nested_transaction():
        return True
    bind = getattr(db, 'bind', None)
    if bind is not None and getattr(bind, 'info', None) and bind.info.get('rota_write') is not None:
        return True
    if hasattr(db, 'get_bind'):
        try:
            conn_bind = db.get_bind()
            if getattr(conn_bind, 'info', None) and conn_bind.info.get('rota_write') is not None:
                return True
        except Exception:
            return True
    return False


def _json_safe_stamp(value):
    """Normalize datetime values (e.g. archived_at in validation_stamp) to UTC/aware ISO strings for hashing."""
    from collections.abc import Mapping
    from datetime import datetime
    from packages.domain.time import aware
    if isinstance(value, datetime):
        return aware(value).isoformat()
    if isinstance(value, Mapping):
        return {k: _json_safe_stamp(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe_stamp(v) for v in value]
    return value


def _snapshot_event_window(workspace, source):
    """Exact (lo, hi) ISO window over which `domain_snapshot` projected blocking events,
    including both `rest_after_duty_run` padding (`context_padding`) and `quota_context` widening."""
    from datetime import date, datetime
    from types import SimpleNamespace
    from apps.api.snapshots import snapshot_window
    from packages.domain.duty_runs import context_padding

    lo = hi = None
    tz = (source.get('organisation') or {}).get('timezone')
    if workspace is not None and tz:
        starts_on = getattr(workspace, 'starts_on', None)
        ends_on = getattr(workspace, 'ends_on', None)
        if starts_on is not None and ends_on is not None:
            ws_dates = SimpleNamespace(
                starts_on=date.fromisoformat(starts_on) if isinstance(starts_on, str) else starts_on,
                ends_on=date.fromisoformat(ends_on) if isinstance(ends_on, str) else ends_on,
            )
            lo, hi = snapshot_window(ws_dates, tz, padding_days=context_padding(source))
    for container in (source.get('quota_context'), (source.get('input_manifest') or {}).get('selection')):
        if not container or not container.get('start') or not container.get('end'):
            continue
        c_lo = datetime.fromisoformat(container['start'])
        c_hi = datetime.fromisoformat(container['end'])
        lo = c_lo if lo is None else min(lo, c_lo)
        hi = c_hi if hi is None else max(hi, c_hi)
    if lo is None or hi is None:
        return None
    return (lo.isoformat(), hi.isoformat())


def _has_recurring_blocking_events(db, department_ids, event_window):
    """True when any active recurring blocking event could project clock-dependent occurrences into `event_window`."""
    if not event_window or not department_ids:
        return False
    from datetime import datetime
    from . import events
    lo, hi = (datetime.fromisoformat(value) for value in event_window)
    event_where = events.blocking_sources(department_ids, lo, hi)['events'][1]
    return db.scalar(select(m.Event.id).where(event_where, m.Event.repeat.is_not(None)).limit(1)) is not None


def _cached_events_current(db, workspace, *, cached_at, event_window, has_recurring_events):
    if not has_recurring_events:
        return True
    if cached_at is None or event_window is None:
        return False
    return occurrences_unchanged_since(db, workspace, cached_at, event_window)


def _staffing_index_key(db, actor, workspace, *, allow_read_only_in_write_tx=False):
    """Complete tenant/department/input currency key for process-local staffing index reuse (1 batched SQL)."""
    if not hasattr(db, 'get_bind') or db.info.get('_planning_preparation') is not None:
        return None, None
    if allow_read_only_in_write_tx:
        if (db.new or db.dirty or db.deleted or db.info.get('_snapshot_input_revisions')
                or (getattr(db, 'in_nested_transaction', None) and db.in_nested_transaction())):
            return None, None
    elif _in_write_transaction(db):
        return None, None
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    from apps.api.settings import quota_policy_limit
    from apps.api.snapshots import (HINT_DATE_UNRESOLVED, draft_policy_hint, event_local_date_for_hint,
                                    remember_baseline_hint)
    from apps.api.workspace_baselines import _latest_ordering
    from packages.domain import quotas as _quotas
    from packages.domain.input_manifest import FORMAT, digest, toolchain

    org_id = actor.organisation_id
    ws_id = workspace.id
    org_depts = select(m.Department.id).where(m.Department.organisation_id == org_id)
    b_sub = (select(m.WorkspaceBaseline.id.label('id'), m.WorkspaceBaseline.payload_hash.label('ph'))
             .where(m.WorkspaceBaseline.workspace_id == ws_id)
             .order_by(*_latest_ordering()).limit(1).subquery())
    er_sub = (select(m.Event.id.label('id'))
              .where(m.Event.department_id.in_(org_depts), m.Event.cancelled.is_(False),
                     m.Event.repeat.is_not(None),
                     m.Event.occurrence_data['type']['blocks_duties'].as_boolean().is_(True))
              .limit(1).subquery())
    null_str = cast(literal(None), String)
    cl_where = (or_(m.PublicationChangeList.workspace_id == ws_id,
                    m.PublicationChangeList.publication_id == workspace.base_publication_id)
                if workspace.base_publication_id
                else (m.PublicationChangeList.workspace_id == ws_id))
    batch_q = union_all(
        select(literal('o').label('k'), cast(m.Organisation.revision, String).label('c1'),
               cast(m.Organisation.input_revision, String).label('c2'),
               cast(m.Organisation.availability_revision, String).label('c3'),
               m.Organisation.timezone.label('c4')).where(m.Organisation.id == org_id),
        select(literal('d'), m.Department.id, cast(m.Department.revision, String),
               cast(m.Department.catalogue_revision, String), null_str)
        .where(m.Department.organisation_id == org_id),
        select(literal('b'), b_sub.c.id, b_sub.c.ph, null_str, null_str),
        select(literal('er'), er_sub.c.id, null_str, null_str, null_str),
        select(literal('p'), m.Policy.id, cast(m.Policy.revision, String), m.Policy.status,
               case((m.Policy.active.is_(True), literal('1')), else_=literal('0')))
        .where(m.Policy.department_id.in_(org_depts), m.Policy.status.in_(('active', 'proposed'))),
        select(literal('u'), m.Publication.id, m.Publication.workspace_id,
               case((m.Publication.current.is_(True), literal('1')), else_=literal('0')),
               cast(m.Publication.effective_until, String))
        .where(m.Publication.department_id.in_(org_depts)),
        select(literal('s'), cast(func.count(m.Shift.id), String), func.min(m.Shift.id),
               func.max(m.Shift.id), cast(func.max(m.Shift.revision), String))
        .where(m.Shift.workspace_id == ws_id),
        select(literal('c'), m.PublicationChangeList.id, cast(m.PublicationChangeList.revision, String),
               m.PublicationChangeList.workspace_id, m.PublicationChangeList.publication_id)
        .where(cl_where),
    )
    org_row = None
    dept_rows = []
    baseline_hint = [None, None]
    any_recurring_event = False
    policy_rows = []
    pub_rows = []
    shift_stamp = (0, None, None, None)
    change_list_stamp = None
    base_pub_cl_rev = None
    for k, c1, c2, c3, c4 in db.execute(batch_q):
        if k == 'o':
            org_row = (int(c1), int(c2), int(c3), c4)
        elif k == 'd':
            dept_rows.append((c1, int(c2), int(c3)))
        elif k == 'b':
            baseline_hint = [c1, c2]
        elif k == 'er':
            any_recurring_event = True
        elif k == 'p':
            policy_rows.append((c1, int(c2), c3, c4 == '1'))
        elif k == 'u':
            pub_rows.append((c1, c2, c3 == '1', c4))
        elif k == 's':
            shift_stamp = (int(c1), c2, c3, int(c4) if c4 is not None else None)
        elif k == 'c':
            if c3 == ws_id:
                change_list_stamp = (c1, int(c2))
            if workspace.base_publication_id and c4 == workspace.base_publication_id:
                base_pub_cl_rev = int(c2)
    if org_row is None:
        return None, None
    dept_rows.sort(key=lambda r: r[0])
    dept_by_id = {r[0]: r for r in dept_rows}
    ws_dept = dept_by_id.get(workspace.department_id)
    if ws_dept is None:
        return None, None
    org_rev, input_rev, avail_rev, timezone = org_row
    dept_ids = [r[0] for r in dept_rows]
    db.info.setdefault('_snapshot_department_ids', {}).setdefault(org_id, dept_ids)
    remember_baseline_hint(db, workspace, baseline_hint[0], baseline_hint[1])
    if any_recurring_event:
        event_local_date = event_local_date_for_hint(
            db, workspace, {'timezone': timezone, 'input_revision': input_rev, 'availability_revision': avail_rev})
        if event_local_date == HINT_DATE_UNRESOLVED:
            return None, None
    else:
        try:
            if not timezone:
                return None, None
            ZoneInfo(timezone)
        except (TypeError, ValueError, ZoneInfoNotFoundError):
            return None, None
        event_local_date = None
    ctx_hint = context_draft_hint(db, workspace)
    val_stamp = (
        baseline_hint, ctx_hint, org_rev, input_rev, avail_rev,
        ws_dept[1], ws_dept[2], workspace.revision, workspace.content_revision,
        workspace.status, workspace.archived_at,
    )
    stamp = {
        'input_manifest_format': FORMAT,
        'input_revision': input_rev,
        'availability_revision': avail_rev,
        'content_revision': workspace.content_revision,
        'baseline': baseline_hint,
        **draft_policy_hint(workspace),
        **ctx_hint,
        **({'event_local_date': event_local_date} if event_local_date is not None else {}),
        'validation_stamp': val_stamp,
        'department_revisions': [list(r) for r in dept_rows],
        'toolchain': digest(toolchain(quota_policy_limit())),
    }
    if workspace.base_publication_id:
        stamp['change_list_revision'] = base_pub_cl_rev
    policy_rows.sort(key=lambda r: r[0])
    pub_rows.sort(key=lambda r: r[0])
    quota_limits = _quotas.cache_limits(quota_policy_limit())
    engine_ref, pool_ref = _engine_refs(db)
    key = (
        engine_ref,
        org_id,
        actor.department_id,
        ws_id,
        workspace.revision,
        snapshot_hash(_json_safe_stamp(stamp)),
        tuple(policy_rows),
        tuple(pub_rows),
        shift_stamp,
        change_list_stamp,
        quota_limits,
        pool_ref,
    )
    meta = (
        event_local_date,
        dept_ids,
        baseline_hint,
        any_recurring_event,
        change_list_stamp is not None,
    )
    return key, meta


def _checkout_staffing_index(base_index, *, target_shift=None, share_ro_caches=False):
    """Check out an isolated, request-local shallow view of a cached people_index without mutating the cached entry."""
    fast = dict(base_index['fast'])
    for cache_key in ('_restriction_interval_cache', '_scope_matches_cache',
                      '_coverage_availability_cache', '_candidate_absence_cache',
                      '_qualification_failures_cache', '_participation_cache',
                      '_categories_cache', '_capabilities_cache', '_series_candidate_cache',
                      '_staffing_selection_cache', '_policy_applies_cache', '_scope_interval_cache',
                      '_line_index_cache', '_bucket_keys_cache', '_cover_trigger_cache',
                      '_restriction_index_cache', '_allocation_match_cache', '_workload_matches_cache',
                      '_workload_normalization_cache', '_distribution_cache',
                      '_leadership_cache', '_person_dates_cache'):
        fast[cache_key] = {}
    # Multi-session checkouts (e.g. Why across several sessions) reuse synthetic
    # candidate seat IDs across different shift times, so only single-session
    # checkouts may share `_assignment_presence_cache`.
    if target_shift is not None:
        fast['_assignment_presence_cache'] = {}
    else:
        fast.pop('_assignment_presence_cache', None)
    # Preserve the prepared date-set cache structure while copying its mutable
    # lookup maps so requests cannot mutate the cached base index.
    base_date_sets = base_index['fast'].get('_date_set_cache')
    if isinstance(base_date_sets, dict) and 'first' in base_date_sets:
        fast['_date_set_cache'] = {
            **base_date_sets,
            'days': dict(base_date_sets['days']),
            'set_ids': dict(base_date_sets['set_ids']),
            'error_days': dict(base_date_sets['error_days']),
            'markers': dict(base_date_sets['markers']),
        }
    else:
        fast.pop('_date_set_cache', None)
    can_share_ro = share_ro_caches or target_shift is None
    checked_out = {
        **base_index,
        'fast': fast,
        'loads': {},
        'dates': {},
        'version': 0,
        'person_version': defaultdict(int),
        'shift_version': defaultdict(int),
        '_target_overridden': not can_share_ro,
    }
    if target_shift is not None:
        tid = target_shift['id']
        old_shift = base_index['by_id'].get(tid)
        if old_shift is not None and not old_shift.get('series_state_frozen'):
            fast['shifts'] = [target_shift if row['id'] == tid else row for row in base_index['fast']['shifts']]
            checked_out['live'] = [target_shift if row['id'] == tid else row for row in base_index['live']]
            checked_out['by_id'] = {**base_index['by_id'], tid: target_shift}
            affected = {p['person_id'] for p in target_shift['participants']}
            if affected:
                new_duties = dict(base_index['duties'])
                for pid in affected:
                    if pid in new_duties:
                        new_duties[pid] = [
                            (target_shift, p, a, b) if row['id'] == tid else (row, p, a, b)
                            for row, p, a, b in new_duties[pid]
                        ]
                checked_out['duties'] = new_duties
    return checked_out


def _get_staffing_bundle(db, actor, workspace, *, precomputed_key=None, index_builder=None,
                         allow_read_only_in_write_tx=False):
    """Return cached immutable draft snapshot + prebuilt people_index for consecutive staffing clicks."""
    key, event_meta = (precomputed_key if precomputed_key is not None
                       else _staffing_index_key(db, actor, workspace,
                                                allow_read_only_in_write_tx=allow_read_only_in_write_tx))
    can_cache = key is not None
    if can_cache:
        with _STAFFING_INDEX_LOCK:
            cached = _lru_get(_STAFFING_INDEX_CACHE, key)
        if cached is not None:
            if _cached_events_current(
                    db, workspace,
                    cached_at=cached['cached_at'],
                    event_window=cached['event_window'],
                    has_recurring_events=cached['has_recurring_events']):
                return cached
            with _STAFFING_INDEX_LOCK:
                _STAFFING_INDEX_CACHE.pop(key, None)

    cached_at = m.now() if can_cache else None
    snapshot_kwargs = {'cache_preview_base': True} if can_cache else {}
    source = domain_snapshot(db, workspace, include_manifest_sources=False, **snapshot_kwargs)
    focus_ids = [row['id'] for row in source['shifts'] if row.get('workspace_id') == workspace.id]
    from .published_changes import validation_scope
    source = _shallow_snapshot_copy(source)
    validation_scope(db, workspace, source)
    source.pop('_published_session_checks', None)
    source['focus_ids'] = focus_ids
    from packages.domain.conditions import active_rules
    policies = active_rules(source['policies'], context=source)
    source['_active_policies'] = policies
    safety = frozenset(
        (p['id'], (p.get('template_line') or {}).get('line'), (p.get('template_line') or {}).get('slot'))
        for p in policies if s.safety_rule(p['definition'])
    )
    department_people = frozenset(
        row['person_id'] for row in source['memberships'] if row['department_id'] == actor.department_id
    )
    if event_meta is not None:
        change_list = event_meta[4] if len(event_meta) > 4 else (
            db.scalar(select(m.PublicationChangeList.id).where(m.PublicationChangeList.workspace_id == workspace.id))
            is not None
        )
    else:
        change_list = (
            db.scalar(select(m.PublicationChangeList.id).where(m.PublicationChangeList.workspace_id == workspace.id))
            is not None
        )
    shifts_by_id = {row['id']: row for row in source['shifts'] if row.get('workspace_id') == workspace.id}
    booked_type_ids = frozenset(row['assignment_type_id'] for row in shifts_by_id.values())
    booked_location_ids = frozenset(row['location_id'] for row in shifts_by_id.values() if row.get('location_id'))
    booked_service_ids = frozenset(sid for row in shifts_by_id.values() for sid in row.get('service_ids', ()))
    base_index = (people_index if index_builder is None else index_builder)(source)
    if can_cache and index_builder is None:
        _prewarm_immutable_base_index(base_index, department_people)
    event_local_date = event_meta[0] if event_meta is not None else None
    dept_ids = event_meta[1] if event_meta is not None else None
    baseline_hint = event_meta[2] if event_meta is not None and len(event_meta) > 2 else None
    any_recurring_event = event_meta[3] if event_meta is not None and len(event_meta) > 3 else True
    # Only the full currency result can rule out blockers before computing the padded window.
    no_blockers = (event_meta is not None and len(event_meta) == 5
                   and any_recurring_event is False and event_local_date is None)
    event_window = _snapshot_event_window(workspace, source) if can_cache and not no_blockers else None
    has_recurring_events = bool(
        can_cache and any_recurring_event and (
            event_local_date is not None
            or _has_recurring_blocking_events(db, dept_ids, event_window)
        )
    )
    from .read_projections import input_stamp as _input_stamp
    has_recurring_blockers = False if (event_meta is not None and not any_recurring_event) else None
    stamp_token = _input_stamp(db, workspace) if can_cache and not workspace.base_publication_id else None
    weight_bytes = _estimate_snapshot_bytes(source, with_index=True) if can_cache else 0
    entry = {
        'source': source,
        'focus_ids': focus_ids,
        'shifts_by_id': shifts_by_id,
        'booked_type_ids': booked_type_ids,
        'booked_location_ids': booked_location_ids,
        'booked_service_ids': booked_service_ids,
        'department_people': department_people,
        'change_list': change_list,
        'safety': safety,
        'base_index': base_index,
        'cached_at': cached_at,
        'event_window': event_window,
        'has_recurring_events': has_recurring_events,
        'baseline_hint': baseline_hint,
        'has_recurring_blockers': has_recurring_blockers,
        'input_stamp': stamp_token,
        'weight_bytes': weight_bytes,
    }
    if can_cache:
        with _STAFFING_INDEX_LOCK:
            for old_key in [k for k in _STAFFING_INDEX_CACHE if k[0]() is None or k[-1]() is None]:
                _STAFFING_INDEX_CACHE.pop(old_key, None)
            _lru_set(_STAFFING_INDEX_CACHE, key, entry, STAFFING_INDEX_CACHE_LIMIT,
                     max_weight=STAFFING_INDEX_CACHE_MAX_BYTES,
                     weight_fn=lambda e: e['weight_bytes'])
    return entry


def _shift_unchanged_raw(proposed_row, saved_row):
    """True when `proposed_row` (raw shift dict before draft-label/series projection) matches `saved_row`."""
    return (proposed_row['revision'] == saved_row['revision']
            and proposed_row['start'] == saved_row['start']
            and proposed_row['end'] == saved_row['end']
            and proposed_row['assignment_type_id'] == saved_row['assignment_type_id']
            and proposed_row.get('location_id') == saved_row.get('location_id')
            and proposed_row.get('service_ids') == saved_row.get('service_ids')
            and proposed_row.get('attributes') == saved_row.get('attributes')
            and proposed_row.get('cancelled', False) == saved_row.get('cancelled', False)
            and proposed_row.get('type_revision') == saved_row.get('type_revision')
            and proposed_row['participants'] == saved_row['participants'])


def _project_cached_shift(base_source, base_fast, workspace_status, saved_row, proposed_row):
    """Apply live draft type labels and dynamic series state to one modified/new shift without rescanning the rota."""
    from packages.domain.capacity_absence import has_capacity_evidence
    from packages.domain.recurrence import CAPACITY_STATE_FIELD, SERIES_STATE_FIELDS, series_definition, series_state, with_state
    from packages.domain.validation import TYPE_LABEL_FIELDS
    from .schedule import LIVE

    row = proposed_row
    if workspace_status in LIVE:
        live_typ = base_source['types'].get(row['assignment_type_id'])
        if live_typ is not None and row.get('type_snapshot') is not None:
            labels = {field: live_typ[field] for field in TYPE_LABEL_FIELDS if field in live_typ}
            if any(row['type_snapshot'].get(field) != value for field, value in labels.items()):
                row = {**row, 'type_snapshot': {**row['type_snapshot'], **labels}}
    definition = series_definition(row)
    is_dynamic = (not row.get('series_state_frozen') and (
        definition.get('usual_assignees_fixed')
        or definition.get('close_when_all_usual_unavailable')
        or has_capacity_evidence(row) or CAPACITY_STATE_FIELD in row
        or row.get('usual_assignee_unavailability')
        or row.get('closure_reason') == 'usual_assignees_unavailable'))
    if is_dynamic:
        if (saved_row is not None and not has_capacity_evidence(row)
                and row['start'] == saved_row['start']
                and row['end'] == saved_row['end']
                and row.get('cancelled', False) == saved_row.get('cancelled', False)
                and row.get('series_snapshot') == saved_row.get('series_snapshot')):
            state_fields = {field: saved_row[field] for field in SERIES_STATE_FIELDS if field in saved_row}
        else:
            state_fields = series_state(base_fast, row)
        row = with_state(row, state_fields)
    return row


def cached_supervisor_context(db, actor, workspace, own_shifts, target, *, populate=False, index_builder=None,
                              is_new_target=False):
    """Reuse (and optionally warm) the cached draft snapshot + people_index for supervisor options.

    `own_shifts` may be None when only `target` was edited or added in-memory; in that case the unchanged
    sessions come directly from the cached bundle without re-reading the workspace's shifts from SQL.
    Never mutates any cached snapshot, index, or shift container."""
    if getattr(workspace, 'base_publication_id', None) is not None:
        return None
    key, event_meta = _staffing_index_key(db, actor, workspace)
    if key is None:
        return None
    # Enforce the session scope bound before populating a large bundle on a cold miss.
    saved_shift_count = key[8][0]
    proposed_count = len(own_shifts) if own_shifts is not None else (saved_shift_count + (1 if is_new_target else 0))
    require(proposed_count <= MAX_SCOPE_SHIFTS, 'STAFFING_SCOPE_LIMIT',
            f'Supervisor options are bounded to {MAX_SCOPE_SHIFTS} sessions. Narrow the planning period.', 409)
    with _STAFFING_INDEX_LOCK:
        entry = _lru_get(_STAFFING_INDEX_CACHE, key)
    if entry is not None and not _cached_events_current(
            db, workspace,
            cached_at=entry['cached_at'],
            event_window=entry['event_window'],
            has_recurring_events=entry['has_recurring_events']):
        with _STAFFING_INDEX_LOCK:
            _STAFFING_INDEX_CACHE.pop(key, None)
        entry = None
    if entry is None:
        if not populate:
            return None
        entry = _get_staffing_bundle(db, actor, workspace, precomputed_key=(key, event_meta),
                                     index_builder=index_builder)
    base_source = entry['source']
    base_index = entry['base_index']
    base_fast = base_index['fast']
    shifts_by_id = entry['shifts_by_id']
    booked_types = entry['booked_type_ids']
    booked_locations = entry['booked_location_ids']
    booked_services = entry['booked_service_ids']

    from datetime import date
    from packages.domain.time import aware, local_midnight
    from packages.domain.validation import draft_type_safety_key, prepare_draft_type_safety

    zone = base_source['organisation']['timezone']
    ws_start = local_midnight(date.fromisoformat(str(workspace.starts_on)), zone)
    ws_end = local_midnight(date.fromisoformat(str(workspace.ends_on)), zone)

    def _row_fits_cache(row):
        if (row['assignment_type_id'] not in booked_types
                or row['assignment_type_id'] not in base_source['types']):
            return False
        if row.get('location_id') and (
                row['location_id'] not in booked_locations
                or row['location_id'] not in base_source['locations']):
            return False
        sids = set(row.get('service_ids', ()))
        if not (sids <= booked_services and sids <= base_source['services'].keys()):
            return False
        if not all(p['person_id'] in base_source['people'] for p in row['participants']):
            return False
        if aware(row['start']) < ws_start or aware(row['end']) > ws_end:
            return False
        return True

    tid = target['id']
    saved_own = [row for row in base_source['shifts'] if row.get('workspace_id') == workspace.id]
    external_shifts = [row for row in base_source['shifts'] if row.get('workspace_id') != workspace.id]

    if own_shifts is None:
        if not _row_fits_cache(target):
            return None
        saved_target = shifts_by_id.get(tid)
        proj_target = _project_cached_shift(base_source, base_fast, workspace.status, saved_target, target)
        changed_pairs = [(saved_target, proj_target)]
        removed_ids = set()
        if saved_target is not None:
            projected_own = [proj_target if row['id'] == tid else row for row in saved_own]
            if proj_target['start'] != saved_target['start']:
                projected_own.sort(key=lambda r: (aware(r['start']), r['id']))
        else:
            projected_own = [*saved_own, proj_target]
            projected_own.sort(key=lambda r: (aware(r['start']), r['id']))
    else:
        changed_pairs = []
        projected_own = []
        seen_ids = set()
        for row in own_shifts:
            rid = row['id']
            seen_ids.add(rid)
            saved_row = shifts_by_id.get(rid)
            if rid != tid and saved_row is not None and _shift_unchanged_raw(row, saved_row):
                projected_own.append(saved_row)
                continue
            if not _row_fits_cache(row):
                return None
            proj_row = _project_cached_shift(base_source, base_fast, workspace.status, saved_row, row)
            changed_pairs.append((saved_row, proj_row))
            projected_own.append(proj_row)
        removed_ids = set(shifts_by_id) - seen_ids

    combined = [*projected_own, *external_shifts]
    source = {**base_source, 'shifts': combined,
              'focus_ids': [row['id'] for row in projected_own]}

    # Update per-shift draft type safety only for modified/new/removed shifts without mutating base_source.
    safety_changed = bool(removed_ids) or any(
        saved_row is None
        or new_row['assignment_type_id'] != saved_row['assignment_type_id']
        or new_row.get('type_revision') != saved_row.get('type_revision')
        or new_row.get('type_snapshot') != saved_row.get('type_snapshot')
        or new_row['start'] != saved_row['start']
        or new_row['end'] != saved_row['end']
        for saved_row, new_row in changed_pairs
    )
    if safety_changed:
        extra_safety = prepare_draft_type_safety(base_source, [new_row for _, new_row in changed_pairs])
        base_safety = base_source.get('_draft_type_safety')
        if base_safety or extra_safety:
            updated_safety = dict(base_safety or {})
            for rid in removed_ids:
                updated_safety.pop(draft_type_safety_key(shifts_by_id[rid]), None)
            for saved_row, new_row in changed_pairs:
                if saved_row is not None:
                    updated_safety.pop(draft_type_safety_key(saved_row), None)
                updated_safety.pop(draft_type_safety_key(new_row), None)
            updated_safety.update(extra_safety)
            if updated_safety:
                source['_draft_type_safety'] = updated_safety
            else:
                source.pop('_draft_type_safety', None)

    checked_out = _checkout_staffing_index(base_index)
    fast = checked_out['fast']
    fast['shifts'] = combined
    fast['focus_ids'] = source['focus_ids']
    if safety_changed:
        if '_draft_type_safety' in source:
            fast['_draft_type_safety'] = source['_draft_type_safety']
        else:
            fast.pop('_draft_type_safety', None)

    same_order = (
        not removed_ids
        and all(
            saved_row is not None
            and saved_row['id'] in base_index['by_id']
            and not inactive(new_row)
            and new_row['start'] == saved_row['start']
            and new_row['end'] == saved_row['end']
            for saved_row, new_row in changed_pairs
        )
    )
    if same_order:
        changed_map = {new_row['id']: new_row for _, new_row in changed_pairs}
        checked_out['live'] = [changed_map.get(row['id'], row) for row in base_index['live']]
        checked_out['by_id'] = {**base_index['by_id'], **changed_map}
    else:
        live = [row for row in combined if not inactive(row)]
        checked_out['live'] = live
        checked_out['by_id'] = {row['id']: row for row in live}
        checked_out['order'] = {row['id']: i for i, row in enumerate(live)}
        new_times = dict(base_index['times'])
        for rid in removed_ids:
            new_times.pop(rid, None)
        for _, new_row in changed_pairs:
            if inactive(new_row):
                new_times.pop(new_row['id'], None)
            else:
                new_times[new_row['id']] = (aware(new_row['start']), aware(new_row['end']))
        checked_out['times'] = new_times

    touched_ids = removed_ids | {new_row['id'] for _, new_row in changed_pairs}
    affected = set()
    for rid in removed_ids:
        affected.update(p['person_id'] for p in shifts_by_id[rid]['participants'])
    for saved_row, new_row in changed_pairs:
        if saved_row is not None:
            affected.update(p['person_id'] for p in saved_row['participants'])
        affected.update(p['person_id'] for p in new_row['participants'])

    if affected:
        order = checked_out['order']
        new_duties = dict(base_index['duties'])
        for pid in affected:
            kept_rows = [d for d in base_index['duties'].get(pid, ()) if d[0]['id'] not in touched_ids]
            for _, new_row in changed_pairs:
                if not inactive(new_row):
                    for p in new_row['participants']:
                        if p['person_id'] == pid:
                            kept_rows.append((new_row, p, aware(p['start']), aware(p['end'])))
            if kept_rows:
                kept_rows.sort(key=lambda d: (d[0]['start'], order[d[0]['id']]))
                new_duties[pid] = kept_rows
            else:
                new_duties.pop(pid, None)
        checked_out['duties'] = new_duties

        base_commitments = fast.get('_supervision_commitments')
        if base_commitments is not None:
            new_commitments = {
                pid: ([(sid, lo, hi) for sid, lo, hi in rows if sid not in touched_ids]
                      if pid in affected else rows)
                for pid, rows in base_commitments.items()
            }
            for _, new_row in changed_pairs:
                if not inactive(new_row):
                    for p in new_row['participants']:
                        new_commitments.setdefault(p['person_id'], []).append(
                            (new_row['id'], aware(p['start']), aware(p['end'])))
            fast['_supervision_commitments'] = new_commitments
    return source, checked_out


def _trial_supervision_commitments(data, shift, participants):
    """Update one session in the prepared commitment index without rescanning the rota."""
    from packages.domain.time import aware
    base = data.get('_supervision_commitments')
    if base is None:
        from packages.domain.validation import supervision_commitments
        return supervision_commitments({**data, 'shifts': [dict(row, participants=participants)
            if row['id'] == shift['id'] else row for row in data['shifts']]})
    people = {row['person_id'] for row in shift['participants']} | {row['person_id'] for row in participants}
    result = {pid: ([(sid, lo, hi) for sid, lo, hi in rows if sid != shift['id']]
                    if pid in people else rows)
              for pid, rows in base.items()}
    for participant in participants:
        result.setdefault(participant['person_id'], []).append(
            (shift['id'], aware(participant['start']), aware(participant['end'])))
    return result


def suggestions(db, actor, value: s.StaffingSuggestionsInput) -> dict:
    require_role(actor, 'coordinator')
    workspace = scoped(db, m.Workspace, value.workspace_id, actor)
    expected(workspace, value.expected_revision)
    require(workspace.status == 'draft', 'WORKFLOW_STATE', 'Staffing suggestions apply only to a draft', 409)
    source = domain_snapshot(db, workspace)
    from .published_changes import validation_scope
    evidence = {}
    validation_scope(db, workspace, source, evidence=evidence)
    source.pop('_published_session_checks', None)
    source['focus_ids'] = [row['id'] for row in source['shifts'] if row.get('workspace_id') == workspace.id]
    require(len(source['focus_ids']) <= MAX_SCOPE_SHIFTS, 'STAFFING_SCOPE_LIMIT',
            f'Staffing evaluation is bounded to {MAX_SCOPE_SHIFTS} candidate/current sessions. Narrow the planning period.', 409)
    shift = next((row for row in source['shifts'] if row['id'] == value.shift_id and row['id'] in source['focus_ids']), None)
    require(shift is not None, 'NOT_FOUND', 'Session not found in this draft', 404)
    was_closed = bool(shift.get('closed'))
    source = {**source, 'shifts': [{**row, 'closed': False, 'series_state_frozen': True} if row['id'] == shift['id'] else row for row in source['shifts']]}
    shift = next(row for row in source['shifts'] if row['id'] == value.shift_id)
    require(not shift['locked'] and not shift['cancelled'], 'ASSIGNMENT_LOCKED',
            'Explicitly unlock or reopen this draft session before staffing it', 409)
    replaced = None
    if value.replace_assignment_id:
        replaced = next((row for row in shift['participants'] if row['id'] == value.replace_assignment_id), None)
        require(replaced is not None, 'NOT_FOUND', 'Participant not found in this session', 404)
        slot = s.ParticipationInterval.model_validate({**fill_slot(shift, replaced), 'team_lead': bool(replaced.get('team_lead'))})
    else:
        require(len(shift['participants']) < 100, 'PARTICIPANT_LIMIT', 'This duty already has the supported maximum participants', 409)
        slot = value.slot or s.ParticipationInterval(start=shift['start'], end=shift['end'])
    # Reuse the actual write contract, including full containment and duplicate limits.
    input_keys = ('assignment_type_id', 'location_id', 'service_ids', 'attributes', 'start', 'end')
    people = {row['person_id'] for row in source['memberships'] if row['department_id'] == actor.department_id}
    already_assigned = {row['person_id'] for row in shift['participants']}
    from .search import text_matches
    if value.search_options:
        require(value.search_options.scope in {'all', 'self'} and (not value.search_options.reference or
            value.search_options.reference.kind == 'people'), 'SEARCH_SCOPE', 'Staffing searches people by their own name', 422)
    def named(row):
        if value.search_options is None:
            return value.search.casefold() in row['display_name'].casefold()
        reference = value.search_options.reference
        return row['id'] == reference.id if reference else text_matches([row['display_name']], value.search, value.search_options)
    matches = sorted((row for pid, row in source['people'].items()
        if pid in people and pid not in already_assigned and named(row)),
        key=lambda row: (row['display_name'].casefold(), row['id']))
    require(len(matches) <= MAX_DIRECTORY_MATCHES, 'STAFFING_DIRECTORY_LIMIT',
            'Too many people match the supported directory. Refine the name search; no truncated result is certified.', 409)
    # Validate the proposed slot even when no directory candidate matches.
    require(slot.start >= s.InstantInterval(start=shift['start'], end=shift['end']).start
            and slot.end <= s.InstantInterval(start=shift['start'], end=shift['end']).end,
            'PARTICIPATION_OUTSIDE_SHIFT', 'Proposed participation must lie inside this session')
    require(slot.start == s.InstantInterval(start=shift['start'], end=shift['end']).start
            and slot.end == s.InstantInterval(start=shift['start'], end=shift['end']).end,
            'FULL_ASSIGNMENT_REQUIRED', 'Staffing options must cover the complete assignment; configure a separate shorter duty when needed')
    if 'policies' in evidence:
        source['_active_policies'] = evidence['policies']
    # Staffing only consumes candidate findings. Aggregate lead diagnostics belong to the
    # full rota check and would rebuild the same duty boundaries for every candidate trial.
    source = prepare_assignment_trials({**source, '_skip_lead_diagnostics': True})
    # Candidate trials change participants only, so what they leave alone answers from one complete check: the stored
    # one while it is current, else a fresh one. A change to a published rota narrows its focus per trial instead.
    session_cache, trial_cache = {}, {}
    reuse = not getattr(workspace, 'base_publication_id', None)
    baseline = (_reusable_parts(_current_validation(workspace, source, source['department'].get('generation_defaults')))
                if reuse and not was_closed else None)
    if baseline is None:
        baseline = evaluate(source, session_cache=session_cache, trial_cache=trial_cache, session_parts=reuse)
    rows = []
    index = people_index(source)
    base = [p for p in shift['participants'] if not replaced or p['id'] != replaced['id']]
    lead_duty = {**shift, 'participants': base}
    lead_data = dict(index['fast'])
    leadership.prepare(lead_data)
    lead_boundaries = leadership.lead_order_boundaries(lead_data, lead_duty)
    for candidate in matches[value.offset:value.offset + value.limit]:
        person_id = candidate['id']
        participant = s.ParticipantInput(person_id=person_id, **slot.model_dump())
        planned = supervision_plan(index, shift, base, {**participant.model_dump(mode='json'),
            'id': 'candidate-' + person_id, 'shift_id': shift['id']}, {}, retain=bool(participant.supervisor_person_id))
        plan = planned['supervision'] if planned else None
        if plan and plan['proposal']:
            participant = s.ParticipantInput.model_validate(plan['proposal'])
        participants = [{key: row[key] for key in ('person_id', 'start', 'end', 'participation', 'overtime', 'segments') if key in row}
                        for row in base] + [participant.model_dump()]
        s.ShiftInput.model_validate({**{key: shift[key] for key in input_keys}, 'participants': participants})
        # No speculative SQL writes, jobs, receipts, history or notification intent.
        candidate_row = {**participant.model_dump(mode='json'),
            'id': str(uuid.uuid5(uuid.NAMESPACE_URL, source['fingerprint'] + shift['id'] + person_id)), 'shift_id': shift['id']}
        lead_failures = leadership.nomination_failures(lead_data, lead_duty, candidate_row, boundaries=lead_boundaries)
        target = {**shift, 'participants': base + [candidate_row]}
        trial = {**source, 'shifts': [target if row['id'] == shift['id'] else row for row in source['shifts']]}
        validation_scope(db, workspace, trial, evidence=evidence,
                         own=[r for r in trial['shifts'] if r.get('workspace_id') == workspace.id])
        if reuse:
            changed = {person_id} | ({replaced['person_id']} if replaced else set())
            trial['_partial'] = {**edit_scope(source, [shift], [target], changed),
                                 'previous': baseline, 'complete': True, 'assignment_only': True}
        result = evaluate(trial, session_cache=session_cache, trial_cache=trial_cache)
        relevant = [finding for finding in result['findings']
                    if finding['person_id'] == person_id or finding['shift_id'] == shift['id']]
        rows.append({'person_id': person_id, 'display_name': candidate['display_name'],
            **({'supervision': plan} if plan else {}),
            'can_lead': not lead_failures, 'lead_failures': lead_failures,
            'whole_candidate_valid': result['valid'] and not (plan and plan['proposal'] is None), 'mandatory_findings_remaining': result['error_count'],
            'advisory_findings_remaining': result['warning_count'],
            'person_blockers': sum(f['severity'] == 'error' and f['person_id'] == person_id for f in result['findings']),
            'findings': relevant[:MAX_FINDINGS], 'findings_total': len(relevant), 'findings_partial': len(relevant) > MAX_FINDINGS})
    from .finding_privacy import redact_candidates
    rows = redact_candidates(db, actor, rows, policies=source.get('policies'))
    return {'workspace_id': workspace.id, 'workspace_revision': workspace.revision, 'shift_id': shift['id'],
        'replace_assignment_id': value.replace_assignment_id, 'slot': slot.model_dump(mode='json'),
        'source_fingerprint': source['fingerprint'], 'request_fingerprint': snapshot_hash(value.model_dump(mode='json')),
        'baseline_mandatory_findings': baseline['error_count'], 'evaluated_at': m.now().isoformat(),
        'candidates': rows, 'total': len(matches), 'offset': value.offset, 'limit': value.limit,
        'has_more': value.offset + len(rows) < len(matches), 'evaluated_count': len(rows),
        'order': 'alphabetical display name, then stable person ID; not a fairness or suitability ranking',
        'basis': 'Current recorded membership, eligibility, capability, availability, official work and shared validator. '
                 'Unknown source completeness is not proof of availability. Remaining findings are not waived. '
                 'Choosing a person changes nothing until an ordinary exact draft preview/save; publication still requires independent review.'}



QUALIFICATION_TEXT = {code: s.FINDING_MESSAGES[code] for code in (
    'PERSON_INACTIVE', 'MEMBERSHIP_MISSING', 'RANK_NOT_ALLOWED', 'ELIGIBILITY_MISSING', 'PROGRAMME_MISSING')}
# One short, private-safe sentence per person blocker: candidate rows and the reason refusal both say it.
BLOCKER_TEXT = {
    'EXTERNAL_ROTATION': 'Away on a rotation during this duty.',
    'UNAVAILABLE': 'Recorded leave or unavailability at this time.',
    'RESTRICTION': 'A protected scheduling restriction applies.',
    'TIME_OVERLAP': 'Already working another duty at this time.',
    'MIN_REST': 'Minimum rest would be breached.',
    'TRAVEL_BUFFER': 'Required travel rest would be breached.',
    'FORBIDDEN_TRANSITION': 'This next-day duty combination is not allowed.',
    'MAX_DUTIES': 'A mandatory limit of 0 duties applies.',
    'MAX_HOURS': 'A mandatory limit of 0 hours applies.',
    'QUOTA_ABOVE_MAXIMUM': 'A mandatory limit of 0 applies.',
    'USUAL_ASSIGNEES_FIXED': 'This session keeps its usual assignees.',
}


def blocker_text(code):
    return BLOCKER_TEXT.get(code, 'This person cannot be assigned to this duty.')


def exclusion_text(code):
    """One sentence for any candidate exclusion: eligibility first, then the person blockers."""
    return QUALIFICATION_TEXT.get(code) or blocker_text(code)


def reason_rows(findings, *, cause_codes=True):
    """Why people can't take a duty, for the picker and a refused save: every reason once, with its own code and words.

    The validator's one eligibility finding becomes its causes, each once for a person on a session; without `cause_codes`
    they keep that finding's code. A double booking keeps the validator's own words: they name the two duties."""
    from packages.domain.validation import programme_missing_message, remediation_type_for
    rows, said = [], set()
    for row in findings:
        detail = row.get('detail') or {}
        causes = detail.get('qualification_failures') if row['code'] == 'NOT_ELIGIBLE' else None
        for code in causes or ():
            key = code, row.get('person_id'), row.get('shift_id')
            if key not in said:
                said.add(key)
                if code == 'PROGRAMME_MISSING':
                    prog_ids = list(dict.fromkeys(detail.get('programme_ids') or ()))
                    prog_names = list(dict.fromkeys(detail.get('required_programme_names') or ()))
                    msg = programme_missing_message(prog_names)
                    cause_detail = ({**({'programme_ids': prog_ids} if prog_ids else {}),
                                     **({'required_programme_names': prog_names} if prog_names else {})} or None)
                else:
                    msg = exclusion_text(code)
                    cause_detail = None
                rows.append({**row, 'code': code if cause_codes else row['code'], 'message': msg, 'detail': cause_detail,
                             'remediation_type': remediation_type_for(code)})
        if not causes:
            code = row['code']
            rows.append({**row, 'message': s.FINDING_MESSAGES.get(code) or blocker_text(code)} if code in {
                'UNAVAILABLE', 'EXTERNAL_ROTATION', 'MAXIMUM_PARTICIPANTS'} else row)
    return rows


def fill_options(db, actor, value: s.FillOptionsInput, *, progress=None, cancelled=None,
                 expected_source=None, snapshot_read=None) -> dict:
    """Everyone who could take one place in a draft session, checked with the shared validator.

    Each person is evaluated on a reduced copy of the rota that keeps everything their own rules can see:
    all of their duties, every session overlapping this one and the people on those sessions, with the
    session and their neighbouring duties in focus. Only findings that adding them creates are reported,
    so existing problems elsewhere do not hide a good fit. Decision support only: nothing is saved, and
    assigning still goes through draft save admission.
    """
    workspace = fill_options_workspace(db, actor, value)
    bundle = _get_staffing_bundle(db, actor, workspace)
    # Candidate trials only need their exact findings. Aggregate lead rejection
    # diagnostics are returned by the complete rota check and would repeat the
    # same boundary work for every candidate here.
    source = {**bundle['source'], '_skip_lead_diagnostics': True}
    focus_ids = bundle['focus_ids']
    require(len(focus_ids) <= MAX_SCOPE_SHIFTS * 2, 'STAFFING_SCOPE_LIMIT',
            'Narrow the planning period to use staffing options.', 409)
    shift = bundle['shifts_by_id'].get(value.shift_id)
    require(shift is not None, 'NOT_FOUND', 'Session not found in this draft', 404)
    require(not shift['locked'] and not shift['cancelled'], 'ASSIGNMENT_LOCKED',
            'Unlock or reopen this session before staffing it', 409)
    replaced = None
    if value.replace_assignment_id:
        replaced = next((row for row in shift['participants'] if row['id'] == value.replace_assignment_id), None)
        require(replaced is not None, 'NOT_FOUND', 'Participant not found in this session', 404)
    department_people = bundle['department_people']
    if value.person_id is not None:
        require(value.person_id in department_people, 'NOT_FOUND', 'Person not found in this department', 404)
        candidates = {value.person_id}
    else:
        candidates = department_people
    if expected_source is not None:
        require(source['fingerprint'] == expected_source, 'STALE_INPUTS',
                'The rota or scheduling inputs changed before staffing options were checked', 409)
    if snapshot_read is not None:
        snapshot_read(source['input_manifest']['selection'])
    if (hasattr(db, 'info') and bundle.get('input_stamp') is not None
            and not _in_write_transaction(db)):
        db.info.setdefault('_staffing_stamp_meta', {})[
            workspace.id, workspace.revision, workspace.content_revision
        ] = (
            bundle.get('has_recurring_blockers'),
            bundle.get('baseline_hint'),
            bundle.get('input_stamp'),
        )
    stamp = assignment_stamp(db, workspace, value.shift_id)
    finding = None
    shift_was_closed = bool(shift.get('closed'))
    if shift_was_closed:
        source = {**source, 'shifts': [{**row, 'closed': False, 'series_state_frozen': True}
                                       if row['id'] == shift['id'] else row for row in source['shifts']]}
        shift = next(row for row in source['shifts'] if row['id'] == value.shift_id)
        index = people_index(source)
        index['fast']['_assignment_presence_cache'] = {}
    else:
        shift = {**shift, 'closed': False, 'series_state_frozen': True}
        index = _checkout_staffing_index(bundle['base_index'], target_shift=shift, share_ro_caches=True)
    index['fast']['_skip_lead_diagnostics'] = True
    if value.finding_key is not None:
        from packages.domain.finding_identity import names_finding
        eval_source = source if shift_was_closed else {
            **source, 'shifts': [shift if row['id'] == shift['id'] else row for row in source['shifts']]}
        current_validation = _current_validation(workspace, eval_source, eval_source['department'].get('generation_defaults'))
        require(not workspace.validation or current_validation is not None, 'ISSUE_GONE',
                'This issue is no longer current on this session; reload the rota check.', 409)

        def reaches(finding):
            for row in finding_observations({'findings': [finding]}):
                ids = {row.get('shift_id'), *((row.get('detail') or {}).get('affected_shift_ids') or [])}
                for hint in row.get('fix_hints') or []:
                    ids.update((hint.get('prefill') or {}).get('shift_ids') or [])
                if shift['id'] in ids or (row['code'] in {'BALANCE_GOAL', 'BALANCE_PAIR'} and any(
                        p['person_id'] == row.get('person_id') for p in shift['participants'])):
                    return True
            return False
        checked = current_validation or evaluate(eval_source, explain_findings=False, _skip_rounds=True)
        finding = next((f for f in checked['findings']
                        if names_finding(value.finding_key, f) and reaches(f)), None)
        require(finding is not None, 'ISSUE_GONE',
                'This issue is no longer current on this session; reload the rota check.', 409)
    # A publication's change list takes no override (publication.change has no reason for one); a draft's reasoned
    # assign (planning.write_shift) accepts one for anything but eligibility, so its fill panel offers it (RUL-E04).
    change_list = bundle['change_list']
    from packages.domain.validation import joining_overtime
    # Per expanded line and number, as the Fix list reads it (rota_summary.fix_list_context): a mixed rule's safety
    # number blocks, its other numbers keep the reasoned override.
    safety = bundle['safety']
    order = {'ok': 0, 'warn': 1, 'blocked': 2}
    from .planning_groups import unrestricted
    from .workspace_access import access_record
    # SW3-A-10: say before anyone is picked that replacing a fixed assignment here is the Rota Coordinator's (guard_changes).
    fixed_refusal = ('Only the Rota Coordinator can change fixed assignments'
                     if replaced is not None and replaced.get('fixed') and not unrestricted(db, actor, access_record(db, workspace)) else None)
    base = {'workspace_id': workspace.id, 'workspace_revision': workspace.revision, 'shift_id': shift['id'],
            **({'assignment_stamp': stamp} if stamp else {}),
            'replace_assignment_id': value.replace_assignment_id, 'replace_refusal': fixed_refusal,
            'slot': {**fill_slot(shift, replaced), **({'overtime': joining_overtime(shift, replaced)} if change_list else {})},
            'source_fingerprint': source['fingerprint'],
            'evaluated_at': m.now().isoformat(),
            'basis': 'Checked against every active rule for this session and each person’s neighbouring duties. '
                     'Best fit first: no new issues, then fewest hours this week. Nothing is saved until you assign.'}
    finalized = set()  # ids of rows already prepared; pages and the final list can order rows differently

    from packages.domain.finding_causes import EDIT_NON_REFUSING_CODES
    from packages.domain.draft_assignment_rules import assignment_limit_key

    def prohibits_override(person_id, finding):
        if finding['severity'] != 'error':
            return False
        if finding.get('kind') == 'NOT ELIGIBLE' or finding['code'] == 'TIME_OVERLAP':
            return True
        detail = finding.get('detail') or {}
        if (finding.get('rule_id'), detail.get('line'), detail.get('slot')) in safety:
            return True
        candidate_finding = {'person_id': person_id, **finding,
            'start': finding.get('start') or base['slot']['start'],
            'end': finding.get('end') or base['slot']['end']}
        if assignment_override_allowed(source, candidate_finding, change_list=change_list):
            return False
        if assignment_limit_key(candidate_finding):
            return True
        if finding['code'] in EDIT_NON_REFUSING_CODES:
            return False
        return True

    from .finding_privacy import redact_candidates, seed_policy_cache
    privacy_cache = {}
    seed_policy_cache(privacy_cache, source.get('policies'))

    def ready_rows(rows):
        unfinalized = [row for row in rows if id(row) not in finalized]
        if unfinalized:
            refusal_indices = []
            for row in unfinalized:
                finalized.add(id(row))
                raw_found = row['findings']
                refusal_idx = next((idx for idx, f in enumerate(raw_found) if prohibits_override(row['person_id'], f)), None)
                row['override_allowed'] = refusal_idx is None
                refusal_indices.append(refusal_idx)
            projected = redact_candidates(db, actor, unfinalized, cache=privacy_cache)
            for row, red_row, refusal_idx in zip(unfinalized, projected, refusal_indices):
                raw_found = row['findings']
                found = red_row['findings']
                row['findings'] = found
                redacted = found is not raw_found
                refusal = found[refusal_idx] if refusal_idx is not None else None
                row.update(candidate_reasons(found, refusal))
                if redacted or (refusal is not None and refusal is not found[0]):
                    row['reason_short'] = candidate_reason_short(row,
                        timezone=source['organisation']['timezone'], types=source.get('types'))
        # Every page uses the final row facts and the same best-fit ordering.
        return sorted(rows, key=lambda r: (order[r['status']], any(f['kind'] == 'NOT ELIGIBLE' for f in r['findings']),
                                          *best_order_key(r['week_hours'], r['rota_hours'], r['person_id'], shift['id'])))

    def page(rows, total):
        if progress:
            progress({**base, 'provisional_page': True, 'evaluated_count': len(rows), 'total': total,
                      'candidates': ready_rows(rows)})

    rows, _ = check_people(source, shift, replaced, candidates, index=index, finding=finding,
                          supervisor_person_id=value.supervisor_person_id, include_reason_short=True,
                          prohibits_override=prohibits_override, progress=page if progress else None, cancelled=cancelled,
                          own_role=change_list, nobody=(left := {}))
    return {**base, **({'handover': left} if left else {}), 'evaluated_at': m.now().isoformat(), 'candidates': ready_rows(rows)}


def fill_slot(shift, replaced=None):
    """The exact participation checked and assigned, including a replacement's partial times. What was decided for the
    person before is no part of the place: nobody chose a role for whoever comes, so rank and skill say it."""
    from packages.domain.validation import joining_overtime
    slot = {'start': shift['start'], 'end': shift['end'], 'participation': 'staff', 'overtime': False, 'segments': []}
    return {**slot, **{key: replaced.get(key, slot[key]) for key in ('start', 'end', 'segments')},
            'overtime': joining_overtime(shift, replaced)} if replaced else slot


def fill_options_workspace(db, actor, value, *, queued=False):
    """Authorize the draft and revision on every job boundary."""
    require_role(actor, 'coordinator')
    options = (defer(m.Workspace.validation),) if queued or value.finding_key is None else ()
    workspace = scoped(db, m.Workspace, value.workspace_id, actor, options=options)
    expected(workspace, value.expected_revision)
    require(workspace.status == 'draft', 'WORKFLOW_STATE', 'Staffing options apply only to a draft', 409)
    if queued:
        require(workspace.archived_at is None, 'WORKFLOW_STATE', 'This draft was discarded; restore it first', 409)
    return workspace


def _fill_options_scope(db, workspace, value):
    """Read one snapshot and resolve the exact replacement seat."""
    source = domain_snapshot(db, workspace, include_manifest_sources=False, cache_write=False)
    focus_ids = [row['id'] for row in source['shifts'] if row.get('workspace_id') == workspace.id]
    require(len(focus_ids) <= MAX_SCOPE_SHIFTS * 2, 'STAFFING_SCOPE_LIMIT',
            'Narrow the planning period to use staffing options.', 409)
    shift = next((row for row in source['shifts'] if row['id'] == value.shift_id
                  and row.get('workspace_id') == workspace.id), None)
    require(shift is not None, 'NOT_FOUND', 'Session not found in this draft', 404)
    require(not shift['locked'] and not shift['cancelled'], 'ASSIGNMENT_LOCKED',
            'Unlock or reopen this session before staffing it', 409)
    replaced = None
    if value.replace_assignment_id:
        replaced = next((row for row in shift['participants'] if row['id'] == value.replace_assignment_id), None)
        require(replaced is not None, 'NOT_FOUND', 'Participant not found in this session', 404)
    if value.person_id is not None:
        require(any(row['person_id'] == value.person_id and row['department_id'] == workspace.department_id
                    for row in source['memberships']),
                'NOT_FOUND', 'Person not found in this department', 404)
    return source, shift, replaced, focus_ids


def _queued_fingerprint(db, workspace):
    """A cold projection can still have a current whole-rota check. Leave its findings deferred."""
    from packages.domain.input_manifest import is_digest, matches_check_manifest

    tokens = fingerprints(db, [workspace], checks={workspace.id: {}}, rebuild=lambda _: False, reload=False)
    token = tokens.get(workspace.id)
    if token is not None and is_digest(token):
        return token
    check = m.Workspace.validation
    row = db.execute(select(check['input_manifest'], check['fingerprint'].as_string(), check['scope'].as_string())
                     .where(m.Workspace.id == workspace.id, m.Workspace.department_id == workspace.department_id,
                            ~holds_escaped_nul(db, check))).one_or_none()
    if row is None:
        return None
    manifest, fingerprint, scope = row
    if scope or not matches_check_manifest(manifest, fingerprint):
        return None
    return cheap_fingerprints(db, [workspace], checks={workspace.id: {'input_manifest': manifest}}).get(workspace.id)


def fill_options_job_scope(db, actor, value: s.FillOptionsInput, *, reuse_projection=False):
    """Validate the queued request and bind it to its semantic fingerprint."""
    workspace = fill_options_workspace(db, actor, value, queued=True)
    if reuse_projection and assignment_stamp_available(db, workspace):
        if fingerprint := _queued_fingerprint(db, workspace):
            shift = m.Shift
            own = shift.workspace_id == workspace.id
            # The draft snapshot's own sessions are exactly the stored draft rows.
            require(db.scalar(select(func.count()).select_from(shift).where(own)) <= MAX_SCOPE_SHIFTS * 2,
                    'STAFFING_SCOPE_LIMIT', 'Narrow the planning period to use staffing options.', 409)
            row = db.execute(select(shift.locked, shift.cancelled).where(own, shift.id == value.shift_id)).one_or_none()
            require(row is not None, 'NOT_FOUND', 'Session not found in this draft', 404)
            require(not row.locked and not row.cancelled, 'ASSIGNMENT_LOCKED',
                    'Unlock or reopen this session before staffing it', 409)
            if value.replace_assignment_id:
                seat = m.Assignment
                require(db.scalar(select(seat.id).where(seat.shift_id == value.shift_id,
                                                         seat.id == value.replace_assignment_id)) is not None,
                        'NOT_FOUND', 'Participant not found in this session', 404)
            if value.person_id is not None:
                member = m.Membership
                require(db.scalar(select(member.id).where(member.department_id == actor.department_id,
                                                          member.person_id == value.person_id).limit(1)) is not None,
                        'NOT_FOUND', 'Person not found in this department', 404)
            return workspace, fingerprint
    source, _, _, _ = _fill_options_scope(db, workspace, value)
    return workspace, source['fingerprint']


@contextmanager
def _ephemeral_snapshot(index):
    """Wrap `index['fast']` in an ephemeral EvaluationSnapshot for the duration of a call so cached
    indexes stay plain dicts and zero EvaluationSnapshot instances survive after the call returns."""
    from packages.domain.conditions import EvaluationSnapshot
    orig = index['fast']
    if type(orig) is EvaluationSnapshot:
        yield orig
        return
    snap = EvaluationSnapshot(orig)
    index['fast'] = snap
    try:
        yield snap
    finally:
        index['fast'] = orig


def _removal_check_people(policies):
    """People who may need more than fixed upper bounds checked on removal. None means anyone."""
    from packages.domain.conditions import has_session_lines, read_for
    from packages.domain.validation import NOT_PERSON_RULES, named_people

    people = set()
    for policy in policies:
        rule = policy['definition']['rule']
        if policy['status'] != 'active' or rule['kind'] in NOT_PERSON_RULES:
            continue
        # Use the same counted copy and necessary person predicate as evaluate. A
        # rank split can hide changing limits in the underlying reading of a copy.
        base, _ = read_for(policy)
        if (rule['kind'] in {'max_duties', 'max_hours'} and rule.get('window') in {'day', 'week'}
                and rule.get('group_by', 'all') == 'all' and '_counted_scope' not in base
                and not base.get('_older_version') and not base['definition'].get('overrides')
                and not has_session_lines(base['definition']['scope'].get('conditions'), {'person_ids'})):
            continue
        named = named_people(policy['definition']['scope'])
        if named is None:
            return None
        people.update(named)
    return frozenset(people)


def people_index(source):
    """What check_people reads about everyone, worked out once per rota: the live sessions and their times, each
    person's duties in session order with their times, each person's dated records and the active rules. Resolve
    issues' Replace checks many places on one rota and keeps the index current with `move_seat`."""
    from packages.domain.conditions import has_session_lines
    from packages.domain.date_sets import prepare_date_sets
    from packages.domain.time import aware
    from packages.domain.quotas import MAX_POLICIES, MAX_ROWS, active_absence_closure_policies, applicable_policies
    from packages.domain.validation import (
        DUTY_RUN_CODES, NOT_PERSON_RULES, SHAPE_KINDS, coverage_boundary_inputs, named_people,
        rest_required_hours, rotation_leave_findings, supervision_commitments,
    )
    overrides = any(p['definition'].get('overrides') for p in source['policies'] if p['status'] == 'active' and p.get('active', True))
    # A read-only caller may have carried a stale prepared _person_rows from an earlier snapshot; rebuild once inside prepare_assignment_trials.
    if '_person_rows' in source:
        clean_source = _shallow_snapshot_copy(source)
        clean_source.pop('_person_rows', None)
    else:
        clean_source = source
    fast = prepare_assignment_trials(clean_source)
    for key in ('_restriction_interval_cache', '_scope_matches_cache', '_workload_matches_cache',
                '_coverage_availability_cache', '_candidate_absence_cache',
                '_qualification_failures_cache', '_participation_cache',
                '_categories_cache', '_capabilities_cache', '_series_candidate_cache', '_staffing_selection_cache'):
        # Keep measured trial reuse inside this request-local snapshot only.
        fast[key] = {}
    fast.pop('_assignment_presence_cache', None)  # Multi-session indexes can try the same candidate with different times.
    fast['_supervision_commitments'] = supervision_commitments(fast)
    quotas = applicable_policies(fast, active=fast['_active_policies']) if fast.get('workspace') else []
    fast['_quota_policies'] = quotas
    fast['_trial_boundary_inputs'] = coverage_boundary_inputs(fast)
    fast['_date_set_cache'] = prepare_date_sets(fast)
    fast['_rotation_leave_findings'] = rotation_leave_findings(fast)
    leadership.prepare(fast)
    # Neither caller-owned nor leadership.prepare's default _scope_interval_cache may leak into resolver trials.
    fast.pop('_scope_interval_cache', None)
    source = fast
    # Build live shifts, times, shift_spans, and duties in a single pass.
    live = []
    by_id = {}
    order = {}
    times = {}
    shift_spans = []
    duties = {}
    for row in source['shifts']:
        sid = row['id']
        s_start_raw, s_end_raw = row['start'], row['end']
        s_start, s_end = aware(s_start_raw), aware(s_end_raw)
        shift_spans.append((s_start, s_end, sid))
        if inactive(row):
            continue
        order[sid] = len(live)
        live.append(row)
        by_id[sid] = row
        times[sid] = (s_start, s_end)
        for p in row['participants']:
            pid = p['person_id']
            p_start_raw, p_end_raw = p['start'], p['end']
            a = s_start if p_start_raw == s_start_raw else aware(p_start_raw)
            b = s_end if p_end_raw == s_end_raw else aware(p_end_raw)
            duties.setdefault(pid, []).append((row, p, a, b))
    for mine in duties.values():
        if len(mine) > 1:
            mine.sort(key=lambda d: d[0]['start'])  # stable: session order within the same start
    rules = fast['policies']
    balance_goals = any(p['definition']['rule']['kind'] == 'balance_goal'
                        and p['definition']['rule']['metric'] != 'workload' for p in rules)
    has_quota_targets = any(p['definition']['rule'].get('comparison') == 'target' for p in quotas)
    bounded = len({p['id'] for p in quotas}) <= source.get('quota_policy_limit', MAX_POLICIES) and len(quotas) <= MAX_ROWS
    own = {'block_quota'} if bounded else set()
    personal = None if overrides else [(rule, named_people(rule['definition']['scope'])
                                        if rule['definition']['rule']['kind'] in own | {'restriction'}
                                        or rule['definition']['rule']['kind'] not in NOT_PERSON_RULES else None) for rule in rules]
    cross_session_cover = any(
        p['status'] == 'active' and p['definition']['rule'].get('aggregation') in {'service', 'service_group'}
        for p in rules)
    has_concurrent_lead = bool(fast.get('_has_concurrent_lead'))
    cross_session_covered_rules = cross_session_cover or has_concurrent_lead or any(
        p['status'] == 'active' and (
            p['definition']['rule']['kind'] in (SHAPE_KINDS | {'spread_evenly', 'supervision_continuity', 'handover_overlap'})
            or (p['definition']['rule']['kind'] == 'allocation_preference'
                and (p['definition']['rule'].get('session_priority')
                     or p['definition']['rule'].get('strict_weekly_group') is not None))
            or p['definition']['rule'].get('aim') == 'least_used_lead'
            or p['definition']['rule'].get('count_scope') == 'concurrent_duties'
        )
        for p in fast['_counted_policies']
    ) or bool(source.get('resources')) or bool(source.get('opening_calendars')) or bool(source.get('wishes'))
    has_duty_run_policies = any(
        p['status'] == 'active' and p['definition']['rule']['kind'] in DUTY_RUN_CODES
        for p in fast['_counted_policies'])
    has_rolling_workload_policies = any(
        p['status'] == 'active'
        and p['definition']['rule']['kind'] in {'max_hours', 'max_duties'}
        and p['definition']['rule'].get('window') == 'rolling'
        for p in fast['_counted_policies'])
    removal_check_people = None
    if has_duty_run_policies and not (overrides or has_rolling_workload_policies
                                     or fast.get('exceptions') or fast.get('_older_rules')):
        removal_check_people = _removal_check_people(fast['_counted_policies'])
    has_consecutive_days_policies = any(
        p['status'] == 'active' and p['definition']['rule']['kind'] == 'max_consecutive_days'
        for p in fast['_counted_policies'])
    weekend_run_policies = [
        p for p in fast['_counted_policies']
        if p['status'] == 'active' and p['definition']['rule']['kind'] == 'max_consecutive_weekends']
    max_rest_travel_hours = max(
        (rest_required_hours(p['definition']['rule'])
         for p in fast['_counted_policies']
         if p['status'] == 'active' and p['definition']['rule']['kind'] in {'min_rest', 'travel_buffer'}),
        default=0.0,
    )
    has_companion_person_rules = any(
        p['status'] == 'active' and p['definition']['rule']['kind'] not in NOT_PERSON_RULES and (
            p['definition']['rule'].get('companion_count') == 'supervisor'
            or has_session_lines((p['definition'].get('scope') or {}).get('conditions'), {'person_ids'})
        )
        for p in fast['_counted_policies'])
    has_supervisor_grouped_person_rules = any(
        p['status'] == 'active' and p['definition']['rule']['kind'] not in NOT_PERSON_RULES
        and p['definition']['rule'].get('group_by') == 'supervisor'
        for p in fast['_counted_policies'])
    from packages.domain.ranked_turns import asks_for_ranked_turns
    has_ranked_turns = any(map(asks_for_ranked_turns, fast['policies']))
    fast['_has_ranked_turns'] = (fast['policies'], has_ranked_turns)
    has_weekly_spread = any(
        p['status'] == 'active'
        and p['definition']['rule']['kind'] == 'spread_evenly'
        and p['definition']['rule'].get('within') in {'calendar_week', 'week', 'rota'}
        for p in fast['_counted_policies'])
    has_sup_continuity = any(
        p['status'] == 'active'
        and p['definition']['rule']['kind'] == 'supervision_continuity'
        for p in fast['_counted_policies'])
    has_global_alloc_rules = any(
        p['status'] == 'active' and (
            (p['definition']['rule']['kind'] == 'allocation_preference'
             and (p['definition']['rule'].get('session_priority')
                  or p['definition']['rule'].get('strict_weekly_group') is not None))
            or p['definition']['rule'].get('aim') == 'least_used_lead'
        )
        for p in fast['_counted_policies']
    ) or bool(source.get('resources')) or bool(source.get('opening_calendars'))
    return {'live': live, 'by_id': by_id, 'order': order,
            'times': times, 'shift_spans': tuple(shift_spans),
            'duties': duties, 'rows_of': fast['_person_rows'], 'personal': personal, 'loads': {}, 'dates': {},
            'version': 0, 'person_version': defaultdict(int), 'shift_version': defaultdict(int),
            'fast': fast, 'balance_goals': balance_goals,
            'has_ranked_turns': has_ranked_turns,
            'has_quota_targets': has_quota_targets,
            'cross_session_cover': cross_session_cover,
            'has_concurrent_lead': has_concurrent_lead,
            'cross_session_covered_rules': cross_session_covered_rules,
            'has_weekly_spread': has_weekly_spread,
            'has_sup_continuity': has_sup_continuity,
            'has_global_alloc_rules': has_global_alloc_rules,
            'has_closure_policies': bool(active_absence_closure_policies(fast)),
            'has_duty_run_policies': has_duty_run_policies,
            'removal_check_people': removal_check_people,
            'has_rolling_workload_policies': has_rolling_workload_policies,
            'has_consecutive_days_policies': has_consecutive_days_policies,
            'weekend_run_policies': weekend_run_policies,
            'max_rest_travel_hours': max_rest_travel_hours,
            'has_companion_person_rules': has_companion_person_rules,
            'has_supervisor_grouped_person_rules': has_supervisor_grouped_person_rules}


def move_seat(index, shift, seat, person_id, supervisor_person_id=None, team_lead=False):
    """Put `person_id` in `seat` of `shift` (a fresh place: their own role, no fixing; only an explicitly checked supervisor or
    lead) and keep `index` current."""
    from packages.domain.time import aware
    old = seat['person_id']
    touched_people = ({old, person_id}
                      | {p['person_id'] for p in shift['participants']}
                      | {p.get('supervisor_person_id') for p in shift['participants'] if p.get('supervisor_person_id')}
                      | ({supervisor_person_id} if supervisor_person_id else set()))
    entry = next((d for d in index['duties'].get(old, ()) if d[1] is seat), None)
    assert entry is not None and entry[0] is shift and entry[2:] == (aware(seat['start']), aware(seat['end'])), \
        'Replace preview requires an indexed seat whose interval has not changed'
    index['duties'][old].remove(entry)
    # Keep incremental balance goal planned totals in sync in O(1) instead of rescanning all shifts.
    planned_store = index.get('incremental_balance_planned')
    if planned_store:
        from packages.domain import fairness as _fairness
        from packages.domain.time import zone_info as _zone_info
        _fast = index['fast']
        _tz = _zone_info(_fast['organisation']['timezone'])
        _day = entry[2].astimezone(_tz).date()
        _seat_before = dict(seat)
        for _gid, _gstate in planned_store.items():
            _goal, _metric, _who_set, _periods, _vals = _gstate[:5]
            if shift['id'] not in _gstate[5]:
                continue
            if old in _who_set and _periods[old][0] <= _day < _periods[old][1]:
                _old_sh = dict(shift, participants=[_seat_before])
                if (_fairness.metric_participants(_metric, _old_sh)
                        and _fairness.goal_applies(_fast, _goal, old, _old_sh, entry[2], entry[3])):
                    _c = _fairness.contribution(_metric, _old_sh, _seat_before)
                    if _c:
                        _rem = _vals.get(old, 0.0) - _c
                        if _rem == 0.0:
                            _vals.pop(old, None)
                        else:
                            _vals[old] = _rem
    from packages.domain.validation import joining_fields
    seat.update(**joining_fields(index['fast'], shift, person_id, seat), person_id=person_id, supervisor_person_id=supervisor_person_id, team_lead=team_lead, fixed=False)
    if planned_store:
        for _gid, _gstate in planned_store.items():
            _goal, _metric, _who_set, _periods, _vals = _gstate[:5]
            if shift['id'] not in _gstate[5]:
                continue
            if person_id in _who_set and _periods[person_id][0] <= _day < _periods[person_id][1]:
                _new_sh = dict(shift, participants=[seat])
                if (_fairness.metric_participants(_metric, _new_sh)
                        and _fairness.goal_applies(_fast, _goal, person_id, _new_sh, entry[2], entry[3])):
                    _c = _fairness.contribution(_metric, _new_sh, seat)
                    if _c:
                        _vals[person_id] = _vals.get(person_id, 0.0) + _c
    mine = index['duties'].setdefault(person_id, [])
    mine.append(entry)
    mine.sort(key=lambda d: (d[0]['start'], index['order'][d[0]['id']]))
    index['loads'].pop(old, None)
    index['loads'].pop(person_id, None)
    comm = index['fast'].get('_supervision_commitments')
    if comm is not None:
        item = (shift['id'], entry[2], entry[3])
        old_list = comm.get(old)
        if old_list is not None and item in old_list:
            old_list.remove(item)
            if not old_list:
                comm.pop(old, None)
        comm[person_id].append(item)
        if len(comm[person_id]) > 1:
            order = index['order']
            comm[person_id].sort(key=lambda c: order.get(c[0], len(order)))
    else:
        from packages.domain.validation import supervision_commitments
        index['fast']['_supervision_commitments'] = supervision_commitments(index['fast'])
    if 'supervision_baseline_raw' in index:
        dirty = index.setdefault('supervision_baseline_dirty', {'shifts': set(), 'people': set()})
        dirty['shifts'].add(shift['id'])
        dirty['people'].update(touched_people)
    index.pop('supervision_baseline', None)
    index.pop('supervision_shift_baselines', None)
    index.pop('supervision_pool', None)
    index.pop('replacement_baseline_session_cache', None)
    index.pop('replacement_quota_baseline', None)
    index.pop('replacement_assignment_signature', None)
    for entry_q in index.get('replacement_person_quota_baseline', {}).values():
        if entry_q.get('complete'):
            entry_q['dirty'].update((old, person_id))
    for _st in index.get('_balance_goal_state', {}).values():
        _st[3].update((old, person_id))
    index.setdefault('quota_dirty_people', set()).update((old, person_id))
    index['version'] = index.get('version', 0) + 1
    p_ver = index.setdefault('person_version', defaultdict(int))
    p_ver[old] += 1
    p_ver[person_id] += 1
    s_ver = index.setdefault('shift_version', defaultdict(int))
    s_ver[shift['id']] += 1
    for name in ('replacement_person_baselines', 'replacement_weekend_baselines',
                 'replacement_supervision_person_baselines', 'replacement_outgoing_before'):
        personal = index.get(name, {})
        for key in list(personal):
            if key[0] in {old, person_id}:
                personal.pop(key)


def supervision_pool_context(data, shift, kept):
    """The rota with only `kept` on `shift`: who could supervise a trainee added there (shared by options)."""
    from packages.domain.conditions import EvaluationSnapshot
    from packages.domain.validation import supervision_commitments
    shifts = [dict(row, participants=kept) if row['id'] == shift['id'] else row for row in data['shifts']]
    commitments = (supervision_commitments({**data, 'shifts': shifts}) if inactive(shift)
                   else _trial_supervision_commitments(data, shift, kept))
    context = (data.view(shifts=shifts, _supervision_commitments=commitments)
               if type(data) is EvaluationSnapshot else {**data, 'shifts': shifts, '_supervision_commitments': commitments})
    return context, dict(shift, participants=kept)


def supervisor_pool(index, data, shift, kept, intervals):
    """Who on this session may supervise a trainee there at these times, before anybody is named to them."""
    from packages.domain.validation import qualified_supervisor, rule_coverage_people
    pool = index.setdefault('supervision_pool', {})
    key = shift['id'], tuple(p['id'] for p in kept), tuple(intervals)
    if key not in pool:
        context, target = supervision_pool_context(data, shift, kept)
        pool[key] = set.intersection(*({p['person_id'] for p in rule_coverage_people(context, target, a, b)
            if qualified_supervisor(context, target, p, a, b)} for a, b in intervals))
    return pool[key]


def _near_shift_ids(index, shift):
    """Cached overlapping shift IDs for `shift` in `index['live']`."""
    from packages.domain.time import aware
    sid = shift['id']
    t = index['times'].get(sid)
    start, end = t if t is not None else (aware(shift['start']), aware(shift['end']))
    cache = index.setdefault('_near_cache', {})
    key = (sid, start, end)
    near = cache.get(key)
    if near is None:
        times = index['times']
        near = frozenset(row_id for row_id, (a, b) in times.items() if a < end and start < b)
        cache[key] = near
    return near


def _select_live_shifts(index, shift_ids, replace_shift=None):
    """Build an ordered shift list from `index['by_id']` in O(|shift_ids| log |shift_ids|) instead of scanning all live shifts."""
    by_id = index['by_id']
    order = index['order']
    ordered_ids = sorted((sid for sid in shift_ids if sid in by_id), key=order.__getitem__)
    if replace_shift is None:
        return [by_id[sid] for sid in ordered_ids]
    rid = replace_shift['id']
    result = [replace_shift if sid == rid else by_id[sid] for sid in ordered_ids]
    if rid not in by_id:
        result.append(replace_shift)
    return result


def _kept_near_shift_ids(index, shift, participants):
    """Overlapping shift IDs in `index['live']` for only the given `participants` (exact for DoubleBooked)."""
    from packages.domain.time import aware
    sid = shift['id']
    t = index['times'].get(sid)
    start, end = t if t is not None else (aware(shift['start']), aware(shift['end']))
    duties = index['duties']
    out = set()
    for p in participants:
        for row, _, a, b in duties.get(p['person_id'], ()):
            if a < end and start < b:
                out.add(row['id'])
    return out


def _shift_has_resource_capacity_overlap(index, shift):
    """True when overlapping live sessions can exceed captured or live location/parent capacity on `shift`."""
    sid = shift['id']
    cache = index.setdefault('_resource_cap_overlap_cache', {})
    in_index = sid in index['by_id']
    if in_index and sid in cache:
        return cache[sid]
    from packages.domain.validation import capacity_ancestor_ids, capacity_limit
    fast = index['fast']
    near = _near_shift_ids(index, shift)
    peers = [index['by_id'][nid] for nid in near if nid != sid and nid in index['by_id']]
    result = False
    if peers:
        captured_ancestors = capacity_ancestor_ids(fast, shift)
        if captured_ancestors:
            peer_ancestors = [set(capacity_ancestor_ids(fast, row)) for row in peers]
            for rid in captured_ancestors:
                limit = capacity_limit(fast, rid)
                if limit is not None and 1 + sum(rid in anc for anc in peer_ancestors) > limit:
                    result = True
                    break
        if not result and (current_cap := fast.get('_current_place_capacity')):
            duties_cap = current_cap.get('duties') or {}
            limits_cap = current_cap.get('limits') or {}
            live_ancestors = duties_cap.get(sid, {}).get('resources', ())
            if live_ancestors:
                peer_live = [set(duties_cap.get(row['id'], {}).get('resources', ())) for row in peers]
                for rid in live_ancestors:
                    if (rid in limits_cap and limits_cap[rid] is not None
                            and 1 + sum(rid in anc for anc in peer_live) > limits_cap[rid]):
                        result = True
                        break
    if in_index:
        cache[sid] = result
    return result


def _shift_can_narrow_near(index, shift, policy_scope):
    """Single guard for narrowing overlapping peer shifts (`near`) to participants' overlapping shifts."""
    if policy_scope is not None:
        return (
            not policy_scope.shift_has_resource_capacity
            and not policy_scope.shift_has_cross_session_cover
            and not policy_scope.shift_has_handover
            and not policy_scope.shift_has_weekly_spread
            and not policy_scope.shift_has_concurrent_lead
            and not policy_scope.shift_has_global_alloc
            and not policy_scope.shift_has_cross_person_shapes
            and not policy_scope.shift_has_wishes
        )
    return (
        not index.get('cross_session_covered_rules')
        and not _shift_has_resource_capacity_overlap(index, shift)
    )


_SHIFT_ONLY_SESSION_KINDS = frozenset({
    'maximum_participants', 'team_lead_requirement', 'supervision_limit',
    'staffing_combinations', 'allocation_overtime',
})


class _ShiftPolicyScope:
    """Per-shift prefiltered policy views that preserve exact evaluation semantics while dropping
    policies scoped to unrelated clinics, services, locations, duty types, or date ranges."""

    __slots__ = (
        'fast', 'shift', 'zone', 'session_matching', 'session_other', '_peer_cache', 'handover_matching',
        'workload_matching', 'workload_other', 'partial_always', 'full_extra',
        'shape_other', 'quota_policies', 'goal_policies',
        'shift_has_handover', 'shift_has_cross_person_shapes',
        'shift_has_cross_session_cover', 'shift_has_weekly_spread',
        'shift_has_concurrent_lead', 'shift_has_resource_capacity',
        'shift_has_global_alloc', 'shift_has_sup_continuity', 'shift_has_wishes',
        '_bundles', '_shift_workload_cache', '_shift_shape_cache',
    )

    def __init__(self, index, shift):
        from packages.domain.ranked_turns import asks_for_ranked_turns
        from packages.domain.time import aware
        from packages.domain.validation import (
            SHAPE_KINDS, effective_type_definition, session_matches, type_department, within_dates,
        )

        fast = index['fast']
        self.fast = fast
        self.shift = shift
        self.zone = fast['organisation']['timezone']
        start, end = aware(shift['start']), aware(shift['end'])
        shift_dept = type_department(fast, shift)
        shift_services = set(shift.get('service_ids') or ())
        shift_type = shift.get('assignment_type_id')
        shift_has_supervision = bool(effective_type_definition(fast, shift).get('supervision'))

        def _matches(policy, target_shift, a, b, dept):
            if policy.get('department_id') not in (None, dept):
                return False
            if not within_dates(policy, a, b, self.zone):
                return False
            scope = policy['definition']['scope']
            if session_matches(fast, scope, target_shift):
                return True
            for key in ('_count_scope', '_counted_scope'):
                cscope = policy.get(key)
                if cscope is not None and cscope is not scope and session_matches(fast, cscope, target_shift):
                    return True
            return False

        def _handover_matches(policy):
            rule = policy['definition']['rule']
            srv = rule.get('service_id')
            if srv and srv not in shift_services:
                return False
            ft, tt = rule.get('from_type_id'), rule.get('to_type_id')
            if ft and tt and shift_type not in (ft, tt):
                return False
            return True

        session_matching = []
        session_other = []
        handover_matching = []
        workload_matching = []
        workload_other = []
        partial_always = []
        full_extra = []
        shape_other = []
        quota_policies = []
        goal_policies = []
        has_concurrent_lead = False
        has_cross_person_shapes = False
        has_sup_continuity_for_shift = False

        for idx, policy in enumerate(fast['policies']):
            if policy.get('status') != 'active' or not policy.get('active', True):
                # Keep inactive/non-active rows in full_extra only if ever inspected; active_rules already filtered.
                partial_always.append((idx, policy))
                continue
            rule = policy['definition']['rule']
            kind = rule['kind']
            if (kind in _SHIFT_ONLY_SESSION_KINDS
                    or (kind == 'minimum_cover' and rule.get('aggregation') not in {'service', 'service_group'})
                    or (kind == 'spread_evenly' and rule.get('within', 'session') == 'session')
                    or (kind == 'allocation_preference' and not rule.get('session_priority')
                        and rule.get('strict_weekly_group') is None and rule.get('aim') != 'least_used_lead')):
                if _matches(policy, shift, start, end, shift_dept):
                    session_matching.append((idx, policy))
                    if kind == 'team_lead_requirement' and rule.get('count_scope', 'duty') == 'concurrent_duties':
                        has_concurrent_lead = True
                else:
                    session_other.append((idx, policy))
            elif kind == 'handover_overlap':
                if _handover_matches(policy):
                    handover_matching.append((idx, policy))
            elif (kind in {'max_duties', 'max_hours'}
                  and rule.get('companion_count') != 'supervisor'
                  and rule.get('group_by') != 'supervisor'):
                if _matches(policy, shift, start, end, shift_dept):
                    workload_matching.append((idx, policy))
                else:
                    workload_other.append((idx, policy))
            elif kind == 'block_quota':
                quota_policies.append((idx, policy))
            elif kind == 'balance_goal':
                if asks_for_ranked_turns(policy) or rule.get('aim') == 'least_used_lead':
                    full_extra.append((idx, policy))
                else:
                    goal_policies.append((idx, policy))
            elif kind == 'supervision_continuity':
                if shift_has_supervision and _matches(policy, shift, start, end, shift_dept):
                    full_extra.append((idx, policy))
                    has_sup_continuity_for_shift = True
            elif kind in SHAPE_KINDS:
                matches_here = _matches(policy, shift, start, end, shift_dept)
                if kind in {'duty_alternation', 'slot_fairness'}:
                    if matches_here:
                        full_extra.append((idx, policy))
                        has_cross_person_shapes = True
                    else:
                        shape_other.append((idx, policy))
                elif kind == 'together_apart':
                    if rule.get('level', 'day') != 'session':
                        full_extra.append((idx, policy))
                        has_cross_person_shapes = True
                    elif matches_here:
                        full_extra.append((idx, policy))
                    else:
                        shape_other.append((idx, policy))
                else:
                    if matches_here:
                        full_extra.append((idx, policy))
                    else:
                        shape_other.append((idx, policy))
            else:
                partial_always.append((idx, policy))

        self.session_matching = tuple(session_matching)
        self.session_other = tuple(session_other)
        self._peer_cache = {}
        self.handover_matching = tuple(handover_matching)
        self.workload_matching = tuple(workload_matching)
        self.workload_other = tuple(workload_other)
        self.partial_always = tuple(partial_always)
        self.full_extra = tuple(full_extra)
        self.shape_other = tuple(shape_other)
        self.quota_policies = tuple(quota_policies)
        self.goal_policies = tuple(goal_policies)
        self.shift_has_handover = bool(handover_matching)
        self.shift_has_cross_person_shapes = has_cross_person_shapes
        self.shift_has_cross_session_cover = bool(index.get('cross_session_cover'))
        self.shift_has_weekly_spread = bool(index.get('has_weekly_spread'))
        self.shift_has_concurrent_lead = has_concurrent_lead
        self.shift_has_resource_capacity = _shift_has_resource_capacity_overlap(index, shift)
        self.shift_has_global_alloc = bool(index.get('has_global_alloc_rules'))
        self.shift_has_sup_continuity = has_sup_continuity_for_shift
        self.shift_has_wishes = bool(fast.get('wishes'))
        self._bundles = {}
        self._shift_workload_cache = {}
        self._shift_shape_cache = {}

    def _extra_matches(self, extra_shifts, policies, cache):
        if not extra_shifts or not policies:
            return ()
        from packages.domain.time import aware
        from packages.domain.validation import session_matches, type_department, within_dates

        fast = self.fast
        zone = self.zone
        matched = set()
        for row in extra_shifts:
            sid = row['id']
            hits = cache.get(sid)
            if hits is None:
                a, b = aware(row['start']), aware(row['end'])
                dept = type_department(fast, row)
                found = []
                for pos, (_, policy) in enumerate(policies):
                    if policy.get('department_id') not in (None, dept):
                        continue
                    if not within_dates(policy, a, b, zone):
                        continue
                    scope = policy['definition']['scope']
                    if session_matches(fast, scope, row):
                        found.append(pos)
                        continue
                    for key in ('_count_scope', '_counted_scope'):
                        cscope = policy.get(key)
                        if cscope is not None and cscope is not scope and session_matches(fast, cscope, row):
                            found.append(pos)
                            break
                hits = cache[sid] = tuple(found)
            if hits:
                matched.update(hits)
        return tuple(sorted(matched))

    def _extra_shapes_for_shifts(self, extra_shifts):
        if not extra_shifts or not self.shape_other:
            return ()
        from packages.domain.time import aware
        from packages.domain.validation import session_matches, type_department, within_dates

        fast = self.fast
        zone = self.zone
        matched = set()
        for row in extra_shifts:
            sid = row['id']
            hits = self._shift_shape_cache.get(sid)
            if hits is None:
                a, b = aware(row['start']), aware(row['end'])
                dept = type_department(fast, row)
                found = []
                for pos, (_, policy) in enumerate(self.shape_other):
                    if (policy.get('department_id') in (None, dept)
                            and within_dates(policy, a, b, zone)
                            and session_matches(fast, policy['definition']['scope'], row)):
                        found.append(pos)
                hits = self._shift_shape_cache[sid] = tuple(found)
            if hits:
                matched.update(hits)
        return tuple(sorted(matched))

    def bundle(self, *, partial=False, extra_shifts=(), session_peers=(), include_quotas=False, include_goals=False):
        from packages.domain.ranked_turns import asks_for_ranked_turns
        from packages.domain.validation import policy_group_tiers

        # Only sessions evaluated for coverage need session rules. Other duties provide person history.
        peers = self._extra_matches(session_peers, self.session_other, self._peer_cache)
        extra_w = self._extra_matches(extra_shifts, self.workload_other, self._shift_workload_cache)
        extra_s = () if partial else self._extra_shapes_for_shifts(extra_shifts)
        key = (partial, include_quotas, include_goals, extra_w, extra_s, peers)
        cached = self._bundles.get(key)
        if cached is not None:
            return cached
        items = [
            *self.session_matching,
            *self.handover_matching,
            *self.workload_matching,
            *self.partial_always,
        ]
        if peers:
            items.extend(self.session_other[pos] for pos in peers)
        if extra_w:
            items.extend(self.workload_other[pos] for pos in extra_w)
        if not partial:
            items.extend(self.full_extra)
            if extra_s:
                items.extend(self.shape_other[pos] for pos in extra_s)
            if include_quotas:
                items.extend(self.quota_policies)
            if include_goals:
                items.extend(self.goal_policies)
        items.sort(key=lambda pair: pair[0])
        policies = [p for _, p in items]
        counted = counting_views(self.fast, policies)
        tiers = policy_group_tiers(policies)
        base_ranked = self.fast.get('_has_ranked_turns')
        has_ranked = (False if isinstance(base_ranked, tuple) and len(base_ranked) == 2
                      and base_ranked[0] is self.fast.get('policies') and not base_ranked[1]
                      else any(map(asks_for_ranked_turns, policies)))
        result = (policies, counted, tiers, has_ranked)
        self._bundles[key] = result
        return result


    def snapshot(self, base_data, *, partial=False, extra_shifts=(), session_peers=(),
                 include_quotas=False, include_goals=False, focus_ids=None):
        """Return an ephemeral EvaluationSnapshot (or dict) with filtered policies and valid fact_token."""
        from packages.domain.conditions import EvaluationSnapshot
        sub_pols, sub_counted, sub_tiers, sub_ranked = self.bundle(
            partial=partial, extra_shifts=extra_shifts, session_peers=session_peers,
            include_quotas=include_quotas, include_goals=include_goals)
        eff_focus = tuple(focus_ids) if focus_ids is not None else tuple(base_data.get('focus_ids') or ())
        skip_ws = bool(base_data.get('_skip_workload_spread'))
        snap_key = ('snap', type(base_data) is EvaluationSnapshot, id(sub_pols), eff_focus, skip_ws)
        cached = self._bundles.get(snap_key)
        if cached is not None:
            return cached, sub_pols
        payload = {
            **base_data,
            'policies': sub_pols,
            '_active_policies': sub_pols,
            '_counted_policies': sub_counted,
            '_policy_group_tiers': sub_tiers,
            '_has_ranked_turns': (sub_pols, sub_ranked),
            '_leadership_cache': {},
        }
        if focus_ids is not None:
            payload['focus_ids'] = list(focus_ids)
        payload.pop('_leadership_policies', None)
        snap = EvaluationSnapshot(payload) if type(base_data) is EvaluationSnapshot else payload
        leadership.prepare(snap)
        snap.pop('_scope_interval_cache', None)
        self._bundles[snap_key] = snap
        return snap, sub_pols


def _shift_policy_scope(index, shift):
    """Build a request-local `_ShiftPolicyScope` for `shift` when no policy overrides exist."""
    if index.get('personal') is None:
        return None
    return _ShiftPolicyScope(index, shift)


def pairing_check(index, data, shift, participants, people, *, policy_scope=None, excluded_setup=None):
    """The session with these participants: its own capacity and the named-supervisor rules of these trainees, not
    department-wide fairness/shapes. The selected placement still receives one complete check."""
    from packages.domain.conditions import EvaluationSnapshot
    from packages.domain.validation import coverage_boundary_inputs
    if 'supervision_boundary_inputs' not in index:
        index['supervision_boundary_inputs'] = data.get('_trial_boundary_inputs') or coverage_boundary_inputs(data)
    replaced_shift = dict(shift, participants=participants)
    narrow_pairing = _shift_can_narrow_near(index, shift, policy_scope)
    extra_shifts = []
    if narrow_pairing and shift['id'] in index['by_id']:
        keep_ids = _kept_near_shift_ids(index, shift, participants)
        keep_ids.add(shift['id'])
        duties = index['duties']
        sid = shift['id']
        for pid in people:
            for row, _, _, _ in duties.get(pid, ()):
                rid = row['id']
                keep_ids.add(rid)
                if rid != sid:
                    extra_shifts.append(row)
        trial_shifts = ([replaced_shift] if len(keep_ids) == 1
                        else _select_live_shifts(index, keep_ids, replace_shift=replaced_shift))
    elif not index.get('cross_session_cover') and shift['id'] in index['by_id']:
        keep_ids = set(_near_shift_ids(index, shift))
        keep_ids.add(shift['id'])
        duties = index['duties']
        sid = shift['id']
        for pid in people:
            for row, _, _, _ in duties.get(pid, ()):
                rid = row['id']
                keep_ids.add(rid)
                if rid != sid:
                    extra_shifts.append(row)
        trial_shifts = _select_live_shifts(index, keep_ids, replace_shift=replaced_shift)
    else:
        sid = shift['id']
        for pid in people:
            for row, _, _, _ in index['duties'].get(pid, ()):
                if row['id'] != sid:
                    extra_shifts.append(row)
        trial_shifts = [replaced_shift if row['id'] == shift['id'] else row for row in data['shifts']]
    extra = {
        '_trial_boundary_inputs': index['supervision_boundary_inputs'],
        'shifts': trial_shifts,
        '_supervision_commitments': _trial_supervision_commitments(data, shift, participants),
        '_reuse_supervision_commitments': True,
        'quota_subjects': (),
        '_partial': {'shifts': {shift['id']}, 'people': set(people)},
    }
    # Only the excluded candidate differs from the empty-seat trial. Without another
    # duty they add no peers even to _kept_near_shift_ids, nor any extra policies.
    # The snapshot cache accepts an empty mapping and replays setup through add().
    if excluded_setup is not None and not extra_shifts:
        extra['_setup_cache'] = excluded_setup
    base = (policy_scope.snapshot(data, partial=True, extra_shifts=extra_shifts)[0]
            if policy_scope is not None else data)
    view = base.view(**extra) if type(base) is EvaluationSnapshot else {**base, **extra}
    checked = evaluate(view,
        explain_findings=False, trial_cache=index.setdefault('supervision_trial_cache', {}),
        workload_hours_cache=index.setdefault('hours_cache', {}))
    return {'findings': [*checked['session_findings'], *checked['person_findings']]}


PAIRING_CODES = frozenset({'SUPERVISION_PAIRING', 'ATTACHMENT_PAIRING'})
PAIRING_TRIALS = 64  # a few trainees and supervisors on one session; beyond it a combination is offered, and saving checks it


def pairings(index, shift, seats, trainees, first=None):
    """Who may supervise each of these trainees, decided for all of them together: one supervisor may lack room for all.

    `seats` names nobody to them yet; `first` is offered first. A combination works when it brings no error that the
    session had not before and that is not there with nobody named. Returns `works` (these combinations), `pools` (per
    trainee everybody with the skill) and `complete` (False: the search stopped early); `offered` says what is on offer.
    When not everybody can have a supervisor as few as possible have none, and rather those for whom no rule asks for one."""
    from packages.domain.feasibility import compare_findings
    from packages.domain.validation import trainee_intervals
    data, seated = index['fast'], {p['person_id']: p for p in seats}
    def order(ident):
        return ident != first, data['people'][ident]['display_name'].casefold(), ident
    pools = {}
    for ident in trainees:
        intervals = trainee_intervals(data, shift, seated[ident])
        pools[ident] = sorted(supervisor_pool(index, data, shift, [p for p in seats if p['person_id'] != ident], intervals)
                              - {ident}, key=order) if intervals else []
    # Whoever comes and can neither supervise these trainees nor needs a supervisor changes nothing here.
    beside = first in seated and not any(first in pool for pool in pools.values()) and not trainee_intervals(data, shift, seated[first])
    key = shift['id'], repr([p for p in seats if not beside or p['person_id'] != first]), tuple(trainees)
    known = index.setdefault('supervision_pairings', {})
    if key in known:
        return known[key]

    pairing_people_needed = (index.get('has_companion_person_rules', True)
                             or index.get('has_supervisor_grouped_person_rules', True))

    def errors(participants):
        return pairing_check(index, data, shift, participants, trainees if pairing_people_needed else ())
    as_it_was = index.setdefault('supervision_pairings_before', {})
    if (shift['id'], tuple(trainees)) not in as_it_was:
        as_it_was[shift['id'], tuple(trainees)] = errors(shift['participants'])
    before, nobody, tried = as_it_was[shift['id'], tuple(trainees)], errors(seats), {}
    def brought(result):
        return {(_candidate_finding_key(f), f['severity']): f for f in compare_findings(before, result)['new_or_worse_findings']}
    anyway = brought(nobody)

    def trial(named):
        """(errors these names bring, trainees left without a supervisor whom a rule asks one for), or None when stopped."""
        key = tuple(named.get(ident) for ident in trainees)
        if key not in tried:
            if len(tried) >= PAIRING_TRIALS:
                return None
            result = errors(hand_over(seats, None, named))
            unpaired = {f['person_id'] for f in finding_observations(result) if f['code'] in PAIRING_CODES and f.get('shift_id') == shift['id']
                        and (f['severity'] == 'error' or named.get(f['person_id']))} & set(trainees)
            codes = {f['code'] for key, f in brought(result).items() if key not in anyway and f['code'] not in PAIRING_CODES}
            tried[key] = codes, {ident for ident in unpaired if not named.get(ident)}, any(named.get(ident) for ident in unpaired)
        return tried[key]

    found, stopped = [], False
    def search(named, left, spare):
        nonlocal stopped
        if named and not stopped:
            row = trial(named)
            stopped = row is None
            # An uneven spread can become even with the next trainee; every other error stays.
            if stopped or row[2] or (row[0] if not left else row[0] - {'SUPERVISION_LEVEL'}):
                return
        if stopped:
            return
        if not left:
            found.append((len(trial(named)[1]), named))
            return
        for supervisor in [*pools[left[0]], *([None] if spare or not pools[left[0]] else [])]:
            search({**named, left[0]: supervisor}, left[1:], spare - (supervisor is None and bool(pools[left[0]])))
    for spare in range(len(trainees) + 1):
        search({}, list(trainees), spare)
        if found or stopped:
            break
    fewest = min((open_ for open_, _ in found), default=0)
    works = [named for open_, named in found if open_ == fewest]
    # Whoever goes without is the same in every combination offered.
    works = [named for named in works if all((named[ident] is None) == (works[0][ident] is None) for ident in trainees)]
    known[key] = {'works': works, 'pools': pools, 'complete': not stopped}
    return known[key]


def offered(plan, trainees, works):
    """For these trainees, what the combinations `works` of a plan leave on offer: per trainee everybody in at least one of
    them (everybody with the skill when the search stopped early), and the combinations, or None where every choice goes
    with every other one."""
    if not plan['complete']:
        return {ident: plan['pools'][ident] for ident in trainees}, None
    choices = {ident: [pid for pid in plan['pools'][ident] if any(named[ident] == pid for named in works)] for ident in trainees}
    pairs = list(dict.fromkeys(tuple(named[ident] for ident in trainees) for named in works))
    return choices, None if math.prod(max(1, len(rows)) for rows in choices.values()) == len(pairs) else [[*pair] for pair in pairs]

def _new_or_worse_findings(index, before, after):
    """`compare_findings` of two whole-rota checks, read only where the placement changed something.

    Its matching key always holds the code, severity, session and person, so findings of different groups never meet.
    A group with the same rows in the same order on both sides matches row by row and adds nothing. Every other group
    is compared whole, because which earlier row a finding is matched with depends on the rows around it."""
    from packages.domain.feasibility import _SUPERVISION_COUNTERPART, _comparison_parts, compare_findings
    from packages.domain.finding_identity import finding_substance
    severities = 'error', 'warning'

    def grouped(check, prior_by_id=None):
        rows, ids = [], defaultdict(list)
        for row in finding_observations(check):
            if row.get('severity') in severities:
                hit = prior_by_id.get(id(row)) if prior_by_id is not None else None
                key = hit[1] if hit is not None and hit[0] is row else (
                    row.get('code'), row['severity'], row.get('shift_id'), row.get('person_id'))
                rows.append((key, row))
                ids[key].append(id(row))
        return rows, ids

    known = index.get('supervision_baseline_groups')
    if known is None or known[0] is not before:
        earlier, earlier_ids = grouped(before)
        earlier_by_id = {id(row): (row, key) for key, row in earlier}
        earlier_by_key = defaultdict(list)
        for key, row in earlier:
            earlier_by_key[key].append(row)
        known = index['supervision_baseline_groups'] = (before, earlier, earlier_ids, earlier_by_id, earlier_by_key, {})
    _, earlier, earlier_ids, earlier_by_id, earlier_by_key, earlier_texts = known
    later, later_ids = grouped(after, earlier_by_id)
    later_by_key = defaultdict(list)
    for key, row in later:
        later_by_key[key].append(row)
    # A supervisor's cap may be cited from its other source, which is another code: those rows always stay.
    same = set()
    for key, key_ids in later_ids.items():
        if key[0] in _SUPERVISION_COUNTERPART:
            continue
        prior_ids = earlier_ids.get(key)
        if prior_ids is None:
            continue
        if key_ids == prior_ids:
            same.add(key)
            continue
        if len(key_ids) != len(prior_ids):
            continue
        if key not in earlier_texts:
            earlier_texts[key] = [repr(row) for row in earlier_by_key[key]]
        if [repr(row) for row in later_by_key[key]] == earlier_texts[key]:
            same.add(key)
    unmatched = index.setdefault('supervision_unmatched_findings', {})
    unmatched_by_id = index.setdefault('supervision_unmatched_by_id', {})
    for key in list(same):
        for row in later_by_key[key]:
            rid = id(row)
            hit = unmatched_by_id.get(rid)
            if hit is not None and hit[0] is row:
                is_unmatched = hit[1]
            else:
                text = repr(row)
                if text not in unmatched:
                    # Without its measure a finding is new even beside its own copy; a quota bound picks its nearest match.
                    unmatched[text] = (bool((row.get('detail') or {}).get('quota_bound'))
                                       or _comparison_parts(finding_substance(row))[3])
                is_unmatched = unmatched[text]
                unmatched_by_id[rid] = (row, is_unmatched)
            if is_unmatched:
                same.discard(key)
                break
    return compare_findings(
        {**before, '_plain_findings': True, 'findings': [
            row for key, row in earlier
            if key[0] in _SUPERVISION_COUNTERPART or key in later_ids and key not in same]},
        {**after, '_plain_findings': True, 'findings': [row for key, row in later if key not in same]},
        severities=severities)['new_or_worse_findings']



def _balance_goal_finding(data, policies_by_id, policy, group, report, r):
    """Build the exact BALANCE_GOAL finding dict emitted by fairness.evaluate_goals + validation.evaluate."""
    from packages.domain import fairness
    from packages.domain.validation import remediation_type_for
    pid = report['policy_id']
    pname = policy['name'] if policy is not None else pid
    rule_id = None if policy is not None and policy.get('builtin') else pid
    src_pol = policies_by_id.get(rule_id) if rule_id else None
    rep_id = reported_rule_id(src_pol) if src_pol else rule_id
    rev = src_pol.get('revision') if isinstance(src_pol, dict) else None
    share_cap = report.get('share_bound') == 'maximum'
    mandatory = share_cap and (report.get('severity') == 'mandatory'
                               or (policy is not None and policy['definition'].get('severity') == 'mandatory'))
    older = mandatory and any(p.get('_older_version') for p in group)
    name = data['people'].get(r['person_id'], {}).get('display_name', 'Someone')
    unit = fairness.unit_for_amount(report['unit'], r['actual'])
    if share_cap:
        tail = f"maximum {r['expected']:g}"
    else:
        aim_s = 'less than 1' if 0 < r['expected'] < 1 else f"about {r['expected']:g}"
        tail = f"aim {aim_s}"
    extra = {**{k: report[k] for k in ('goal_id', 'count_bucket') if k in report},
             **{k: r[k] for k in ('prior', 'planned', 'actual', 'expected', 'low', 'high', 'status')},
             **({'older_version': True} if older else {}),
             **({'rule_tier': (data.get('_policy_group_tiers') or {}).get((rep_id, None, None), 1)} if rep_id else {})}
    return {'code': 'BALANCE_GOAL', 'message': f"{pname}: {name} has {r['actual']:g} {unit}, {tail}",
            'shift_id': None, 'person_id': r['person_id'], 'start': None, 'end': None,
            'severity': 'error' if mandatory and not older else 'warning', 'rule_id': rep_id,
            'rule_version': rev if isinstance(rev, int) and rev >= 1 else None,
            'remediation_type': remediation_type_for('BALANCE_GOAL', policy=src_pol, detail=extra),
            'detail': extra, 'outside_rota': False}


def _prewarm_immutable_base_index(base_index, department_people):
    """Precompute immutable balance-goal and full-quota baselines on `base_index` BEFORE caching (zero post-cache mutation)."""
    if base_index.get('balance_goals') and not base_index.get('has_quota_targets'):
        from packages.domain import fairness
        data = base_index['fast']
        if data.get('workspace'):
            balance = fairness.balance_goals(data)
            groups = [g for g in fairness.goal_groups(data, balance) if g[0]['definition']['rule']['metric'] != 'workload']
            if groups:
                work_data = dict(data)
                work_data['_distribution_cache'] = {}
                work_data['_fair_share_eligibility'] = {}
                all_policies = {p['id']: p for p in data['policies'] + balance}
                first, last = fairness.rota_dates(work_data)
                built = []
                ok = True
                for group in groups:
                    goal = fairness.comparison_goal(group)
                    rule = goal['definition']['rule']
                    metric = rule['metric']
                    if (rule.get('distribution', 'people') != 'people'
                            or metric in ('workload', 'weekends', 'lead_turns', 'supervision', 'pair_exposure')
                            or rule.get('share_by') == 'supervisable_sessions'):
                        ok = False
                        break
                    people, _, prior, source_rows, base_meta, _, _, offered, dials, share_terms = fairness._report_context(work_data, goal)
                    who = people['who']
                    if not who or base_meta.get('applies_to_nobody') or base_meta.get('workload_spread'):
                        continue
                    periods = {pid: (max(first, s_d), min(last, e_d))
                               for pid in who for s_d, e_d in (fairness.goal_period(work_data, goal, pid),)}
                    base_vals_raw, _ = fairness.planned(work_data, goal, who, people['partners'])
                    base_vals = dict(base_vals_raw)
                    aim = rule['aim']
                    offered_share = rule.get('share_by') == 'offered' and aim != 'target'
                    base_total = sum(prior[q] + base_vals.get(q, 0.0) for q in who)
                    shares = fairness.expected_shares(base_total, {}, {}, terms=share_terms) if share_terms is not None else {}
                    base_expected, base_by_pid = {}, {}
                    for q in who:
                        if aim == 'target':
                            if source_rows:
                                e = sum(row['expected'] for row in source_rows[q])
                            else:
                                s_d, e_d = fairness.goal_period(work_data, goal, q)
                                e = (rule.get('person_amounts', {}).get(q, rule.get('amount') or 0)
                                     * max(0.0, (min(last, e_d) - s_d).days) / max(1, (e_d - s_d).days))
                        else:
                            e = 0.0 if offered_share and not offered[q] else float(shares[q])
                        base_expected[q] = e
                        x = prior[q] + base_vals.get(q, 0.0)
                        lo, hi, tol = fairness.band(metric, e, dials[q])
                        st = 'within' if offered_share and not offered[q] else fairness.status(metric, x, e, aim, dials[q], tolerance=tol)
                        base_by_pid[q] = (st, round(x, 2), round(lo, 2), None if aim == 'max_min' else round(hi, 2))
                    built.append((goal, group, all_policies.get(base_meta['policy_id']), base_meta, metric, aim,
                                  offered_share, who, set(who), {pid: i for i, pid in enumerate(who)}, periods, prior,
                                  offered, dials, share_terms, base_vals, base_total, base_expected, base_by_pid))
                base_index['_immutable_balance_goals'] = tuple(built) if ok else False
    q_pols = base_index['fast'].get('_quota_policies')
    if (q_pols and not base_index.get('has_closure_policies')
            and (not base_index.get('balance_goals') or base_index.get('_immutable_balance_goals') not in (None, False))):
        from packages.domain import quotas as _quotas
        from packages.domain.conditions import EvaluationSnapshot
        audience = frozenset(department_people)
        if audience and len(audience) <= _quotas.MAX_SUBJECTS:
            fast = base_index['fast']
            duties = base_index['duties']
            order = base_index['order']
            def _ps(subject):
                unchanged = {row['id']: row for row, _, _, _ in duties.get(subject, ())}
                return (unchanged[sid] for sid in sorted(unchanged, key=order.__getitem__))
            extra = {'quota_subjects': audience, '_quota_person_shifts': _ps,
                     '_quota_cache': {}, '_reuse_supervision_commitments': True,
                     '_staffing_baseline': 'quota_baseline'}
            view = fast.view(**extra) if type(fast) is EvaluationSnapshot else {**fast, **extra}
            checked = evaluate(view, quota_only=True, quota_goals=True, explain_findings=False)
            report = checked['quota_report']
            if report is None or report['complete']:
                by_person, standalone, rows_by_pid = defaultdict(list), [], defaultdict(list)
                for obs in finding_observations(checked):
                    if _standalone_balance_finding(obs):
                        standalone.append(obs)
                    else:
                        by_person[obs.get('person_id')].append(obs)
                if report and report.get('rows'):
                    for row in report['rows']:
                        rows_by_pid[row['person_id']].append(row)
                base_index['_immutable_quota_full'] = (
                    True, {k: tuple(v) for k, v in by_person.items()}, tuple(standalone),
                    {k: tuple(v) for k, v in rows_by_pid.items()}, audience,
                )


def _prepare_incremental_balance_goals(index, shift, kept):
    """O(1)-shift-delta balance goal evaluator for additive people-distributed goals, else None."""
    if not index.get('balance_goals') or index.get('has_quota_targets'):
        return None
    from packages.domain import fairness
    from packages.domain.recurrence import series_definition
    from packages.domain.time import aware, zone_info
    if series_definition(shift).get('usual_assignees_fixed', False):
        return None
    data = index['fast']
    if not data.get('workspace'):
        return None
    balance = fairness.balance_goals(data)
    groups = [g for g in fairness.goal_groups(data, balance) if g[0]['definition']['rule']['metric'] != 'workload']
    if not groups:
        return lambda _participants, *, seats_is_kept=False: []
    policies_by_id = {p['id']: p for p in data['policies']}
    all_policies = {p['id']: p for p in data['policies'] + balance}
    data.setdefault('_distribution_cache', {})
    data.setdefault('_fair_share_eligibility', {})
    tz = zone_info(data['organisation']['timezone'])
    first, last = fairness.rota_dates(data)
    focus = set(data['focus_ids'])
    closures = fairness.active_absence_closure_policies(data)
    shift_counted = shift['id'] in focus and fairness.counts_in_workload_targets(data, shift, policies=closures)
    use_ro = index.get('version', 0) == 0 and not index.get('_target_overridden')
    planned_cache = None if use_ro else index.setdefault('incremental_balance_planned', {})

    def _shift_contribs(goal, metric, who_set, periods, target_shift):
        out = {}
        for p in fairness.metric_participants(metric, target_shift):
            pid = p.get('person_id')
            if pid not in who_set:
                continue
            a, b = aware(p['start']), aware(p['end'])
            if periods[pid][0] <= a.astimezone(tz).date() < periods[pid][1] and fairness.goal_applies(
                    data, goal, pid, target_shift, a, b):
                out[pid] = out.get(pid, 0.0) + fairness.contribution(metric, target_shift, p)
        return out

    def _base_goal_state(base_vals, goal, metric, aim, offered_share, who, prior, source_rows, offered, dials, share_terms):
        base_total = sum(prior[q] + base_vals.get(q, 0.0) for q in who)
        shares = fairness.expected_shares(base_total, {}, {}, terms=share_terms) if share_terms is not None else {}
        base_expected, base_by_pid = {}, {}
        for q in who:
            if aim == 'target':
                if source_rows:
                    e = sum(row['expected'] for row in source_rows[q])
                else:
                    s_d, e_d = fairness.goal_period(data, goal, q)
                    e = (goal['definition']['rule'].get('person_amounts', {}).get(
                        q, goal['definition']['rule'].get('amount') or 0)
                         * max(0.0, (min(last, e_d) - s_d).days) / max(1, (e_d - s_d).days))
            else:
                e = 0.0 if offered_share and not offered[q] else float(shares[q])
            base_expected[q] = e
            x = prior[q] + base_vals.get(q, 0.0)
            lo, hi, tol = fairness.band(metric, e, dials[q])
            st = 'within' if offered_share and not offered[q] else fairness.status(metric, x, e, aim, dials[q], tolerance=tol)
            base_by_pid[q] = (st, round(x, 2), round(lo, 2), None if aim == 'max_min' else round(hi, 2))
        return base_total, base_expected, base_by_pid

    cached_goals = index.get('_immutable_balance_goals') if use_ro else None
    if cached_goals is False:
        return None
    if cached_goals is None:
        meta_list = index.get('_balance_goal_meta')
        if meta_list is False:
            return None
        if meta_list is None:
            built_meta = []
            for group in groups:
                goal = fairness.comparison_goal(group)
                rule = goal['definition']['rule']
                metric = rule['metric']
                if (rule.get('distribution', 'people') != 'people'
                        or metric in ('workload', 'weekends', 'lead_turns', 'supervision', 'pair_exposure')
                        or rule.get('share_by') == 'supervisable_sessions'):
                    index['_balance_goal_meta'] = False
                    return None
                people, _, prior, source_rows, base_meta, _, _, offered, dials, share_terms = fairness._report_context(data, goal)
                who = people['who']
                if not who or base_meta.get('applies_to_nobody') or base_meta.get('workload_spread'):
                    continue
                periods = {pid: (max(first, s_d), min(last, e_d))
                           for pid in who for s_d, e_d in (fairness.goal_period(data, goal, pid),)}
                aim = rule['aim']
                built_meta.append((fairness.goal_identity(goal), goal, group, all_policies.get(base_meta['policy_id']),
                                   base_meta, metric, aim, rule.get('share_by') == 'offered' and aim != 'target',
                                   who, set(who), {pid: i for i, pid in enumerate(who)}, periods, prior, source_rows,
                                   offered, dials, share_terms, people['partners']))
            meta_list = index['_balance_goal_meta'] = tuple(built_meta)
        built_goals = []
        state_cache = index.setdefault('_balance_goal_state', {})
        for (gid, goal, group, policy, base_meta, metric, aim, offered_share, who, who_set,
             who_rank, periods, prior, source_rows, offered, dials, share_terms, partners) in meta_list:
            if planned_cache is not None and gid in planned_cache:
                base_vals = planned_cache[gid][4]
            else:
                base_vals_raw, _ = fairness.planned(data, goal, who, partners)
                base_vals = dict(base_vals_raw)
                if planned_cache is not None:
                    counted_focus = frozenset(r['id'] for r in data['shifts'] if r['id'] in focus
                                              and fairness.counts_in_workload_targets(data, r, policies=closures))
                    planned_cache[gid] = (goal, metric, who_set, periods, base_vals, counted_focus)
            prev_st = state_cache.get(gid)
            cur_total = sum(prior[q] + base_vals.get(q, 0.0) for q in who)
            if prev_st is not None and prev_st[0] == cur_total:
                base_total, base_expected, base_by_pid, dirty_q = prev_st
                for q in dirty_q:
                    if q in base_expected:
                        e, x = base_expected[q], prior[q] + base_vals.get(q, 0.0)
                        lo, hi, tol = fairness.band(metric, e, dials[q])
                        st = 'within' if offered_share and not offered[q] else fairness.status(metric, x, e, aim, dials[q], tolerance=tol)
                        base_by_pid[q] = (st, round(x, 2), round(lo, 2), None if aim == 'max_min' else round(hi, 2))
                dirty_q.clear()
            else:
                base_total, base_expected, base_by_pid = _base_goal_state(
                    base_vals, goal, metric, aim, offered_share, who, prior, source_rows, offered, dials, share_terms)
                state_cache[gid] = (base_total, base_expected, base_by_pid, set())
            built_goals.append((goal, group, policy, base_meta, metric, aim, offered_share, who, who_set, who_rank,
                                periods, prior, offered, dials, share_terms, base_vals, base_total, base_expected,
                                base_by_pid))
        cached_goals = tuple(built_goals)

    if not shift_counted or not cached_goals:
        return lambda _participants, *, seats_is_kept=False: []

    prepared_goals = []
    for item in cached_goals:
        (goal, group, policy, base_meta, metric, aim, offered_share, who, who_set, who_rank,
         periods, prior, offered, dials, share_terms, base_vals, base_total, base_expected, base_by_pid) = item
        orig_contrib = _shift_contribs(goal, metric, who_set, periods, shift)
        kept_contrib = _shift_contribs(goal, metric, who_set, periods, dict(shift, participants=kept))
        kept_diff = {pid: d for pid in set(orig_contrib) | set(kept_contrib)
                     if (d := kept_contrib.get(pid, 0.0) - orig_contrib.get(pid, 0.0)) != 0.0}
        prepared_goals.append((goal, group, policy, base_meta, metric, aim, offered_share, who, who_set, who_rank,
                               periods, prior, offered, dials, share_terms, base_total, base_expected,
                               base_vals, orig_contrib, kept_diff, sum(kept_diff.values()), base_by_pid, {}))

    def _eval_person_goal(base_meta, policy, group, metric, aim, offered_share, q,
                          prior_q, planned_q, offered_q, dial_q, e, old):
        if offered_share and not offered_q:
            return None
        x = prior_q + planned_q
        lo, hi, tol = fairness.band(metric, e, dial_q)
        st = fairness.status(metric, x, e, aim, dial_q, tolerance=tol)
        if st == 'within':
            return None
        rx, rlo, rhi = round(x, 2), round(lo, 2), (None if aim == 'max_min' else round(hi, 2))
        if old is not None and old[0] == st:
            _, o_act, o_lo, o_hi = old
            if (st == 'below' and min(0, rx - rlo) >= min(0, o_act - o_lo)
                    or st == 'above' and rhi is not None and o_hi is not None and min(0, rhi - rx) >= min(0, o_hi - o_act)):
                return None
        return _balance_goal_finding(data, policies_by_id, policy, group, base_meta,
                                     {'person_id': q, 'prior': round(prior_q, 2), 'planned': round(planned_q, 2),
                                      'actual': rx, 'expected': round(e, 2), 'low': rlo, 'high': rhi, 'status': st})

    def evaluate_delta(candidate_participants, *, seats_is_kept=False):
        findings = []
        for (goal, group, policy, base_meta, metric, aim, offered_share, who, who_set, who_rank,
             periods, prior, offered, dials, share_terms, base_total, base_expected,
             base_vals, orig_contrib, kept_diff, kept_delta_total, base_by_pid, total_cache) in prepared_goals:
            if seats_is_kept and candidate_participants:
                delta_c = _shift_contribs(goal, metric, who_set, periods,
                                          dict(shift, participants=[candidate_participants[-1]]))
                if not delta_c and not kept_diff:
                    continue
                if not delta_c:
                    diffs, delta_total = kept_diff, kept_delta_total
                elif not kept_diff:
                    diffs, delta_total = delta_c, sum(delta_c.values())
                else:
                    diffs = dict(kept_diff)
                    for pid, val in delta_c.items():
                        v = diffs.get(pid, 0.0) + val
                        diffs[pid] = v if v != 0.0 else diffs.pop(pid, None)
                        if diffs.get(pid) is None:
                            diffs.pop(pid, None)
                    delta_total = kept_delta_total + sum(delta_c.values())
            else:
                delta_c = _shift_contribs(goal, metric, who_set, periods,
                                          dict(shift, participants=candidate_participants))
                diffs = {pid: d for pid in set(orig_contrib) | set(delta_c)
                         if (d := delta_c.get(pid, 0.0) - orig_contrib.get(pid, 0.0)) != 0.0}
                if not diffs:
                    continue
                delta_total = sum(diffs.values())
            if not diffs:
                continue
            cand_total = base_total + delta_total
            if aim == 'target' or share_terms is None or delta_total == 0.0:
                for q in sorted(diffs, key=who_rank.__getitem__):
                    f = _eval_person_goal(base_meta, policy, group, metric, aim, offered_share, q,
                                          prior[q], base_vals.get(q, 0.0) + diffs[q], offered[q], dials[q],
                                          base_expected[q], base_by_pid.get(q))
                    if f is not None:
                        findings.append(f)
            else:
                tc = total_cache.get(cand_total)
                if tc is None:
                    shares = fairness.expected_shares(cand_total, {}, {}, terms=share_terms)
                    unchanged_findings = []
                    for q in who:
                        f = _eval_person_goal(base_meta, policy, group, metric, aim, offered_share, q,
                                              prior[q], base_vals.get(q, 0.0), offered[q], dials[q],
                                              float(shares[q]), base_by_pid.get(q))
                        if f is not None:
                            unchanged_findings.append((who_rank[q], q, f))
                    tc = (shares, unchanged_findings)
                    total_cache[cand_total] = tc
                shares, unchanged_findings = tc
                changed_out = []
                for q in sorted(diffs, key=who_rank.__getitem__):
                    f = _eval_person_goal(base_meta, policy, group, metric, aim, offered_share, q,
                                          prior[q], base_vals.get(q, 0.0) + diffs[q], offered[q], dials[q],
                                          float(shares[q]), base_by_pid.get(q))
                    if f is not None:
                        changed_out.append((who_rank[q], f))
                # Merge in exact `who` order to preserve 100% parity with fairness.evaluate_goals.
                if not changed_out:
                    findings.extend(f for _, q, f in unchanged_findings if q not in diffs)
                else:
                    ci, cn = 0, len(changed_out)
                    for rank, q, f in unchanged_findings:
                        if q in diffs:
                            continue
                        while ci < cn and changed_out[ci][0] < rank:
                            findings.append(changed_out[ci][1])
                            ci += 1
                        findings.append(f)
                    while ci < cn:
                        findings.append(changed_out[ci][1])
                        ci += 1
        return findings

    return evaluate_delta


def _session_cache_for(index, policies):
    # Session replay checks attendance and availability, but assumes a fixed policy set.
    key = tuple(map(id, policies))
    return index.setdefault('replacement_session_caches', {}).setdefault(key, {})


def supervision_plan(index, shift, kept, candidate, info, *, selected=None, retain=False, resolution_keys=None,
                     require_proposal=False, quota_scope=None, check_quota_baseline=None, choices_only=False, arranged=None,
                     incremental_balance=None, quota_safe_fn=None, policy_scope=None, prepared_pool=None):
    """One named association, checked in the complete roster; never move any other seat. `arranged`: the possible
    supervisors, each with the other seats as `pairings` found them to work together. `prepared_pool` supplies only
    the trainee intervals and their common pool for this proposal, never the result of a pairing trial."""
    from packages.domain.conditions import EvaluationSnapshot, snapshot_with_token
    from packages.domain.feasibility import compare_findings
    from packages.domain.validation import coverage_boundary_inputs, trainee_intervals, policy_applies, PERSON_ROWS
    from packages.domain.validation_scope import affected_sessions
    from packages.domain.time import aware, zone_info
    from datetime import timedelta
    data = index['fast']
    intervals, pool = prepared_pool if prepared_pool is not None else (trainee_intervals(data, shift, candidate), None)
    if not intervals:
        return None
    if policy_scope is None:
        policy_scope = _shift_policy_scope(index, shift)
    if 'supervision_boundary_inputs' not in index:
        index['supervision_boundary_inputs'] = data.get('_trial_boundary_inputs') or coverage_boundary_inputs(data)
    if quota_scope is not None:
        # A change list's saved scope describes earlier amendments, not this replacement.
        saved_scope = {'person_rule_subjects', 'quota_subjects', 'quota_dates', '_published_session_checks'}
        if any(key in data for key in saved_scope):
            cleaned = {key: value for key, value in data.items() if key not in saved_scope}
            cleaned.update(_trial_boundary_inputs=index['supervision_boundary_inputs'], _skip_workload_spread=True)
            data = snapshot_with_token(EvaluationSnapshot, cleaned, data.fact_token) if type(data) is EvaluationSnapshot else cleaned
        elif type(data) is EvaluationSnapshot:
            data = data.view(_trial_boundary_inputs=index['supervision_boundary_inputs'], _skip_workload_spread=True)
        else:
            data = {**data, '_trial_boundary_inputs': index['supervision_boundary_inputs'], '_skip_workload_spread': True}
    elif type(data) is EvaluationSnapshot:
        data = data.view(_trial_boundary_inputs=index['supervision_boundary_inputs'], _skip_workload_spread=True)
    else:
        data = {**data, '_trial_boundary_inputs': index['supervision_boundary_inputs'], '_skip_workload_spread': True}
    cache = index.setdefault('supervision_session_cache', {})

    trial_cache = index.setdefault('replacement_trial_cache', {})
    can_inc = not index.get('cross_session_cover', False)
    shift_local_safe = _shift_can_narrow_near(index, shift, policy_scope)
    use_reduced = (quota_scope is not None and shift_local_safe
                   and (not index.get('balance_goals', False) or incremental_balance is not None)
                   and resolution_keys is None)
    want_goals = ((index.get('balance_goals', False) and incremental_balance is None)
                  or index.get('has_quota_targets', False))

    def _view(base, **private):
        return base.view(**private) if type(base) is EvaluationSnapshot else {**base, **private}

    def _scoped_base(shifts_list, focused_sessions, *, include_quotas=False, include_goals=False):
        if policy_scope is None:
            return data
        sid = shift['id']
        extra_s = [row for row in shifts_list if row['id'] != sid]
        return policy_scope.snapshot(
            data, partial=False, extra_shifts=extra_s,
            session_peers=([row for row in extra_s if row['id'] in focused_sessions]
                           if len(focused_sessions) > 1 else ()),
            include_quotas=include_quotas, include_goals=include_goals)[0]

    def incremental_scope(previous, changed_shifts, changed_people):
        if (not can_inc or previous is None or not isinstance(previous.get('_session_parts'), list)
                or not isinstance(previous.get('_person_parts'), dict)):
            return None
        spans = index.get('shift_spans')
        affected = affected_sessions(data['shifts'], changed_shifts, spans=spans) | {row['id'] for row in changed_shifts}
        zone = zone_info(data['organisation']['timezone'])
        dates = set()
        for row in changed_shifts:
            s_day = aware(row['start']).astimezone(zone).date()
            e_day = aware(row['end']).astimezone(zone).date()
            dates.update((s_day + timedelta(days=offset)).isoformat()
                         for offset in range((e_day - s_day).days + 1))
        leave_people = {row['person_id'] for row in data.get('availability', ())
                        if row['kind'] == 'approved_leave'} & changed_people
        if leave_people:
            focus = set(data['focus_ids'])
            affected.update(row['id'] for row in data['shifts'] if row['id'] in focus
                            and any(p['person_id'] in leave_people for p in row['participants']))
        return {'shifts': affected, 'people': changed_people, 'dates': dates, 'include_resources': True,
                'previous': previous, 'complete': True, 'assignment_only': True}

    def _quota_source_for(proposed_shift, cand_pid):
        if quota_scope is None or not index['fast']['_quota_policies'] or index.get('has_closure_policies'):
            return None
        duties_map = index['duties']
        order_map = index['order']
        quota_facts = index.get('replacement_quota_facts')
        if quota_facts is None:
            from packages.domain.date_sets import prepare_date_sets
            quota_facts = {name: index['fast'][name] for name in PERSON_ROWS if name in index['fast']}
            quota_facts.update(_person_rows=index['fast']['_person_rows'],
                               _quota_cache=index.setdefault('replacement_quota_cache', {}),
                               shifts=index['fast']['shifts'],
                               _date_set_cache=index['fast'].get('_date_set_cache') or prepare_date_sets(index['fast']),
                               _quota_participant_count=sum(len(row['participants']) for row in index['fast']['shifts']))
            index['replacement_quota_facts'] = quota_facts
        kept_pids = {p['person_id'] for p in kept}

        def quota_person_shifts(subject):
            unchanged = {row['id']: row for row, _, _, _ in duties_map.get(subject, ()) if row['id'] != shift['id']}
            if (subject == cand_pid or subject in kept_pids) and proposed_shift['id'] in order_map:
                unchanged[proposed_shift['id']] = proposed_shift
            return (unchanged[sid] for sid in sorted(unchanged, key=order_map.__getitem__))

        return {**quota_facts, '_quota_person_shifts': quota_person_shifts,
                '_quota_participant_count': quota_facts['_quota_participant_count'] + max(0, len(kept) + 1 - len(shift['participants']))}

    pairing_people_needed = (index.get('has_companion_person_rules', True)
                             or index.get('has_supervisor_grouped_person_rules', True))

    def _reduced_session_scope(participants):
        """Overlapping sessions whose session-level checks can change when `shift` changes, plus any shifts
        overlapping those peer sessions so their own double-booked status stays exact."""
        focused_sessions = frozenset(_kept_near_shift_ids(index, shift, participants) | {shift['id']})
        extra_near = set()
        if len(focused_sessions) > 1:
            by_id = index['by_id']
            for other_id in focused_sessions:
                if other_id != shift['id']:
                    other_shift = by_id.get(other_id)
                    if other_shift is not None:
                        extra_near.update(_kept_near_shift_ids(index, other_shift, other_shift['participants']))
        return focused_sessions, extra_near

    def trial(participant, *, pairing_only=False, previous=None, skip_quota=False, reduced_scope=None):
        if pairing_only:
            return pairing_check(index, data, shift, kept + [participant],
                                 {candidate['person_id']} if pairing_people_needed else (),
                                 policy_scope=policy_scope)
        proposed_shift = dict(shift, participants=kept + [participant])
        changed_people = (
            {p['person_id'] for p in shift['participants']}
            | {p['person_id'] for p in kept}
            | {participant['person_id']}
            | {p.get('supervisor_person_id') for p in [*shift['participants'], *kept, participant]
               if p.get('supervisor_person_id')}
        )
        commitments = _trial_supervision_commitments(data, shift, kept + [participant])
        eff_quota_scope = ({**quota_scope, 'quota_subjects': ()} if skip_quota and quota_scope is not None
                           else (quota_scope or {}))
        quota_source = None if skip_quota else _quota_source_for(proposed_shift, participant['person_id'])
        if use_reduced:
            focused_sessions, extra_near = (reduced_scope if reduced_scope is not None
                                            else _reduced_session_scope([*shift['participants'], *kept, participant]))
            person_subjects = changed_people
            own = {row['id'] for pid in person_subjects for row, _, _, _ in index['duties'].get(pid, ())}
            keep_ids = focused_sessions | extra_near | own
            focus_set = set(data['focus_ids'])
            keep_shifts = _select_live_shifts(index, keep_ids, replace_shift=proposed_shift)
            reduced_focus = [row['id'] for row in keep_shifts if row['id'] in focus_set]
            base_snap = _scoped_base(
                keep_shifts, focused_sessions,
                include_quotas=bool(not skip_quota and eff_quota_scope.get('quota_subjects')
                                    and index['fast'].get('_quota_policies')),
                include_goals=want_goals,
            )
            proposed = _view(base_snap, shifts=keep_shifts, focus_ids=reduced_focus,
                             person_rule_subjects=person_subjects,
                             _supervision_commitments=commitments,
                             _reuse_supervision_commitments=True,
                             **eff_quota_scope)
            return evaluate(proposed, session_cache=_session_cache_for(index, base_snap['policies']),
                            explain_findings=False, trial_cache=trial_cache, quota_source=quota_source,
                            include_fairness_goals=want_goals, session_focus=focused_sessions)
        proposed = _view(data,
                         shifts=[proposed_shift if row['id'] == shift['id'] else row for row in data['shifts']],
                         _supervision_commitments=commitments,
                         _reuse_supervision_commitments=True,
                         **eff_quota_scope)
        scope = incremental_scope(previous, [shift], changed_people)
        return evaluate(proposed, session_cache=cache, explain_findings=False, trial_cache=trial_cache,
                        quota_source=quota_source, include_fairness_goals=want_goals,
                        previous_scope=scope)

    def proposal(participant):
        return s.ParticipantInput.model_validate({key: participant[key] for key in s.ParticipantInput.model_fields
                                                 if key in participant}).model_dump(mode='json')

    choices = []
    if not retain:
        # Same attendance, eligibility, restrictions, grant and independent-commitment helpers as validation.
        if pool is None:
            pool = arranged or supervisor_pool(index, data, shift, kept, intervals)
        supervisors = set(pool) - {candidate['person_id']}
        from packages.domain.supervision_levelling import levelled_order, session_spread_policies
        balanced = any(session_spread_policies(
            data['policies'],
            lambda policy, member, duty, lo, hi: policy_applies(data, policy, member, duty, lo, hi),
            candidate['person_id'], shift, lo, hi)
                       for lo, hi in intervals)
        ordered = levelled_order(supervisors, [p.get('supervisor_person_id') for p in kept]) if balanced else sorted(
            supervisors, key=lambda pid: (data['people'][pid]['display_name'].casefold(), pid))
        if arranged:
            choices, ordered = [{'supervisor_person_id': pid, 'display_name': data['people'][pid]['display_name'],
                                 'proposal': proposal({**candidate, 'supervisor_person_id': pid})} for pid in ordered], []
        if require_proposal and len(ordered) == 1:
            # Best mode needs only the complete trial below for the sole possible pairing; blocked rows are discarded.
            pid = ordered[0]
            choices.append({'supervisor_person_id': pid, 'display_name': data['people'][pid]['display_name'],
                            'proposal': proposal({**candidate, 'supervisor_person_id': pid})})
            ordered = []
        unpaired = trial(candidate, pairing_only=True) if ordered else None
        for pid in ordered:
            named = {**candidate, 'supervisor_person_id': pid}
            result = trial(named, pairing_only=True)
            # Capacity findings belong to the supervisor; whole-roster comparison must see them too.
            if compare_findings(unpaired, result, protect_intervals=True)['new_or_worse_findings'] or any(
                    f['code'] in {'SUPERVISION_PAIRING', 'ATTACHMENT_PAIRING'}
                    and f.get('person_id') == candidate['person_id'] and f.get('shift_id') == shift['id']
                    for f in finding_observations(result)):
                continue
            choices.append({'supervisor_person_id': pid, 'display_name': data['people'][pid]['display_name'],
                            'proposal': proposal(named)})
    chosen = (next((c for c in choices if c['supervisor_person_id'] == selected), None) if selected
              else choices[0] if len(choices) == 1 else None)
    if arranged and chosen:
        kept = arranged[chosen['supervisor_person_id']]
    if choices_only:
        return {**info, 'supervision': {'choices': choices, 'choice_required': not retain and not selected and len(choices) > 1,
                'proposal': proposal(candidate) if retain else chosen['proposal'] if chosen else None}}
    if require_proposal and not retain and chosen is None:
        # Best-first never selects an unpaired/ambiguous proposal. It needs no whole-rota verdict for that refusal.
        return {**info, 'supervision': {'proposal': None}}
    final_seat = candidate if retain or chosen is None else {**candidate, 'supervisor_person_id': chosen['supervisor_person_id']}
    with_quota_scope = quota_scope is not None
    raw_baseline = None
    reduced_scope = None
    if use_reduced:
        reduced_scope = _reduced_session_scope([*shift['participants'], *kept, final_seat])
        focused_sessions, extra_near = reduced_scope
        shift_baselines = index.setdefault('supervision_shift_baselines', {})
        base_people = ({p['person_id'] for p in shift['participants']}
                       | {p['person_id'] for p in kept}
                       | {p.get('supervisor_person_id') for p in [*shift['participants'], *kept]
                          if p.get('supervisor_person_id')})
        p_ver = index.get('person_version', {})
        s_ver = index.get('shift_version', {})
        peer_scope = (
            (focused_sessions, tuple((sid, s_ver.get(sid, 0)) for sid in sorted(focused_sessions | extra_near)))
            if len(focused_sessions) > 1 else ()
        )
        s_key = (shift['id'], s_ver.get(shift['id'], 0), len(shift['participants']),
                 tuple((pid, p_ver.get(pid, 0)) for pid in sorted(base_people)), peer_scope)
        if s_key not in shift_baselines:
            own_base = {row['id'] for pid in base_people for row, _, _, _ in index['duties'].get(pid, ())}
            focus_set = set(data['focus_ids'])
            base_shifts = _select_live_shifts(index, focused_sessions | extra_near | own_base)
            base_focus = [row['id'] for row in base_shifts if row['id'] in focus_set]
            base_snap = _scoped_base(base_shifts, focused_sessions)
            base_view = _view(base_snap, shifts=base_shifts, focus_ids=base_focus,
                              person_rule_subjects=base_people, quota_subjects=(),
                              _reuse_supervision_commitments=True,
                              _staffing_baseline='supervision_baseline')
            s_base = evaluate(base_view, session_cache=_session_cache_for(index, base_snap['policies']),
                              explain_findings=False, trial_cache=trial_cache,
                              include_fairness_goals=False, session_focus=focused_sessions)
            if any(_quota_finding(row) for row in finding_observations(s_base)):
                s_base = {**s_base, 'findings': [row for row in finding_observations(s_base) if not _quota_finding(row)],
                          '_plain_findings': True}
            shift_baselines[s_key] = s_base
            index['supervision_baseline'] = s_base
        baseline = shift_baselines[s_key]
    else:
        if 'supervision_baseline' not in index:
            # Share the whole-rota safety and non-quota findings across supervised proposals.
            baseline_data = _view(data, quota_subjects=()) if with_quota_scope else data
            baseline_fairness = not with_quota_scope or index.get('balance_goals', False)
            raw_entry = index.get('supervision_baseline_raw')
            dirty = index.pop('supervision_baseline_dirty', None)
            if raw_entry is not None and raw_entry[0] == with_quota_scope and can_inc:
                if dirty and dirty['shifts']:
                    dirty_shifts = [index['by_id'][sid] for sid in dirty['shifts'] if sid in index['by_id']]
                    refresh_scope = incremental_scope(raw_entry[1], dirty_shifts, dirty['people'])
                    raw_baseline = evaluate(_view(baseline_data, _staffing_baseline='supervision_baseline'),
                                            session_cache=cache, explain_findings=False, trial_cache=trial_cache,
                                            session_parts=True, include_fairness_goals=baseline_fairness,
                                            previous_scope=refresh_scope)
                else:
                    raw_baseline = raw_entry[1]
            else:
                raw_baseline = evaluate(_view(baseline_data, _staffing_baseline='supervision_baseline'),
                                        session_cache=cache, explain_findings=False, trial_cache=trial_cache,
                                        session_parts=True, include_fairness_goals=baseline_fairness)
            index['supervision_baseline_raw'] = (with_quota_scope, raw_baseline)
            if with_quota_scope and any(_quota_finding(row) for row in finding_observations(raw_baseline)):
                baseline = {**raw_baseline, 'findings': [row for row in finding_observations(raw_baseline) if not _quota_finding(row)],
                            '_plain_findings': True}
            else:
                baseline = raw_baseline
            index['supervision_baseline'] = baseline
        baseline = index['supervision_baseline']
        raw_entry = index.get('supervision_baseline_raw')
        raw_baseline = raw_entry[1] if raw_entry is not None and raw_entry[0] == with_quota_scope else None
    skip_sup_quota = bool(
        quota_safe_fn is not None and quota_scope is not None
        and quota_scope.get('quota_subjects') == {candidate['person_id']}
        and quota_safe_fn(candidate['person_id'], final_seat))
    result = trial(final_seat, previous=raw_baseline, skip_quota=skip_sup_quota, reduced_scope=reduced_scope)
    def split_quotas(check):
        quota_rows, other_rows = [], []
        for row in finding_observations(check):
            (quota_rows if _quota_finding(row) else other_rows).append(row)
        return ({**check, 'findings': quota_rows, '_plain_findings': True},
                {**check, 'findings': other_rows, '_plain_findings': True})

    if skip_sup_quota:
        base_quota = {'findings': []}
    elif quota_scope is None:
        base_quota, baseline = split_quotas(baseline)
    elif result.get('quota_report') is None and not data.get('_skip_staffing_quota'):
        # Both sides use the same expanded catalogue and dates. Truncation always produces an incomplete report.
        base_quota = {'findings': []}
    else:
        base_quota, _ = split_quotas(check_quota_baseline(quota_scope['quota_subjects']))
    trial_quota, non_quota = split_quotas(result)
    changes = ([] if skip_sup_quota
               else _with_unresolved_quotas(_new_candidate_findings(base_quota, trial_quota), trial_quota, base_quota))
    non_quota_changes = _new_or_worse_findings(index, baseline, non_quota)
    if use_reduced and non_quota_changes:
        cand_pid = candidate['person_id']
        if any(f.get('person_id') == cand_pid for f in non_quota_changes):
            cand_mine = index['duties'].get(cand_pid, ())
            has_cand_wish = any(w.get('person_id') == cand_pid for w in (data.get('wishes') or ()))
            if (cand_mine or has_cand_wish) and cand_pid not in {p['person_id'] for p in shift['participants']}:
                focus_set = set(data['focus_ids'])
                cand_own = {row['id']: row for row, _, _, _ in cand_mine}
                cand_shifts = list(cand_own.values())
                cand_focus = [sid for sid in cand_own if sid in focus_set]
                if has_cand_wish and shift['id'] not in cand_own:
                    cand_shifts.append(dict(shift, participants=kept))
                    if shift['id'] in focus_set:
                        cand_focus.append(shift['id'])
                if cand_focus:
                    p_cache = index.setdefault('replacement_supervision_person_baselines', {})
                    p_key = (cand_pid, index.get('person_version', {}).get(cand_pid, 0), len(cand_mine), has_cand_wish,
                             shift['id'] if has_cand_wish else None)
                    if p_key not in p_cache:
                        base_snap = _scoped_base(cand_shifts, focused_sessions=())
                        p_view = _view(base_snap, shifts=cand_shifts, focus_ids=cand_focus,
                                       person_rule_subjects={cand_pid}, skip_coverage=True,
                                       _skip_staffing_quota=True, _allow_session_cache_with_skip_coverage=True,
                                       _reuse_supervision_commitments=True,
                                       _staffing_baseline='person_baseline')
                        p_cache[p_key] = evaluate(p_view, explain_findings=False,
                                                  session_cache=index.setdefault('replacement_baseline_session_cache', {}),
                                                  trial_cache=trial_cache, include_fairness_goals=False)
                    p_findings = [row for row in finding_observations(p_cache[p_key]) if not _quota_finding(row)]
                    if p_findings:
                        enriched = {**baseline, '_plain_findings': True,
                                    'findings': [*finding_observations(baseline), *p_findings]}
                        non_quota_changes = _new_or_worse_findings(index, enriched, non_quota)
    changes += non_quota_changes
    if incremental_balance is not None and not data.get('_skip_staffing_quota'):
        final_participant = (candidate if retain or chosen is None
                             else {**candidate, 'supervisor_person_id': chosen['supervisor_person_id']})
        changes.extend(incremental_balance(kept + [final_participant], seats_is_kept=not arranged))
    errors = [f for f in changes if f['severity'] == 'error']
    warnings = [f for f in changes if f['severity'] == 'warning']
    remaining = [f for f in finding_observations(result)
                 if f['severity'] == 'error' and f.get('shift_id') == shift['id']]
    required = not retain and not selected and len(choices) > 1
    if required:
        # Without a choice the offered trial remains unpaired; this is an explicit decision, not a rule waiver.
        errors = [f for f in errors if not (f['code'] in {'SUPERVISION_PAIRING', 'ATTACHMENT_PAIRING'}
                  and f.get('person_id') == candidate['person_id'] and f.get('shift_id') == shift['id'])]
        warnings.append({'code': 'SUPERVISOR_CHOICE_REQUIRED', 'message': 'Choose a named supervisor before assigning.',
                         'severity': 'warning', 'rule_id': None})
    if selected and chosen is None and not retain:
        errors.append({'code': 'SUPERVISOR_SELECTION_INVALID', 'message': 'This supervisor cannot take this pairing; choose a current option.',
                       'severity': 'error', 'rule_id': None})
    if not errors and not required and remaining:
        warnings.append({'code': 'SESSION_FINDINGS_REMAIN', 'severity': 'warning', 'rule_id': None,
                         'message': 'Other blocking findings remain on this session; review its current check.'})
    reasons = [{**{k: f[k] for k in ('code', 'severity', 'rule_id', 'message', 'detail', 'start', 'end', 'person_id', 'shift_id') if k in f},
                'kind': REASON_KIND.get(f['code'], 'RULE')} for f in [*errors, *warnings]]
    status = 'blocked' if errors else 'warn' if warnings else 'ok'
    if resolution_keys is not None:
        info['resolves'] = None if required else _resolves_target(result, resolution_keys)
    return {**info, 'status': status, 'fills': status != 'blocked' and not required and not remaining and
            not any(r['status'] == 'gap' for r in result['coverage'] if r['shift_id'] == shift['id']),
            'findings': reasons, 'supervision': {'choices': choices, 'choice_required': required,
                'proposal': proposal(candidate) if retain else chosen['proposal'] if chosen else None}}


def check_people(source, shift, replaced, candidates, best=False, index=None, *, retain_assignment=False, finding=None,
                 supervisor_person_id=None, include_reason_short=False, session_safety=True, prohibits_override=None,
                 progress=None, cancelled=None, holds=None, own_role=False, nobody=None):
    """Each of `candidates` (not already on the session) checked for one place on it: eligibility, then only the
    findings adding them creates (see fill_options). Returns (rows in name order, the slot they would take).

    `best`: only the best available person, in fill options' order (no new finding, then only advisory ones; fewest
    hours this week, then in the rota (both rounded to tenths), then a per-session stable shuffle of person ids),
    stopping at the first with no new finding. Returns ([that row] or [], slot); never someone a mandatory rule blocks.
    Resolve issues' Replace.
    People the auto-schedule's own cheap tests rule out (not qualified, away, restricted or on leave then) are skipped
    before the full check, as the auto-schedule skips them.

    `index`: `people_index(source)` when the caller checks many places on the same rota (kept current by `move_seat`).
    `retain_assignment`: Why compares the same seat, including its named supervisor and lead flag.
    `holds` (issues.seat_duties): each candidate is tried leading and supervising as the person replaced did.
    `own_role`: each candidate is checked as `joining_fields` says and the change then makes them (a published duty, and Replace).
    `nobody`: a dict that receives who may supervise the trainees of the person replaced if nobody comes (published duties only).
    `finding`: a server-validated current session issue; resolves is unknown unless the existing covered trial
    checks all its constraints. Only session-local minimum cover is supported for additions, not replacements."""
    if index is None:
        index = people_index(source)
        # All trials for this session keep reservation times and planned presence, including across pairings.
        index['fast']['_assignment_presence_cache'] = {}
    with _ephemeral_snapshot(index):
        return _check_people(
            source, shift, replaced, candidates, best=best, index=index, retain_assignment=retain_assignment,
            finding=finding, supervisor_person_id=supervisor_person_id, include_reason_short=include_reason_short,
            session_safety=session_safety, prohibits_override=prohibits_override, progress=progress,
            cancelled=cancelled, holds=holds, own_role=own_role, nobody=nobody,
        )


def _check_people(source, shift, replaced, candidates, best=False, index=None, *, retain_assignment=False, finding=None,
                  supervisor_person_id=None, include_reason_short=False, session_safety=True, prohibits_override=None,
                  progress=None, cancelled=None, holds=None, own_role=False, nobody=None):
    from datetime import timedelta
    from zoneinfo import ZoneInfo
    from packages.domain.time import aware, local_midnight, week_start_of, zone_info
    from packages.domain.validation import (qualification_failures, is_trainee, PERSON_ROWS, index_person_rows,
        trainee_intervals, attendance_blockers, policy_group_tiers, rotation_blocks, available_for_coverage, blocking_restrictions, policy_applies,
        pair_scope, pair_matches, forbidden_transition_concerns, forbidden_transition_pairs, named_people, rest_required_hours, shortest_rest_hours,
        workload_selected, workload_gaps, workload_weekend_violations, deciding, exception_for,
        effective_type_definition, joining_fields, NOT_PERSON_RULES)
    from packages.domain.date_sets import prepare_date_sets
    from packages.domain.validation import supervision_commitments
    live, times, duties, rows_of = index['live'], index['times'], index['duties'], index['rows_of']
    index['fast']['_person_dates_cache'] = index['dates']
    kept = [p for p in shift['participants'] if not replaced or p['id'] != replaced['id']]
    slot = fill_slot(shift, replaced)
    if retain_assignment and replaced:
        slot = {key: replaced.get(key, value) for key, value in slot.items()}

    def seat_of(pid):
        return {**slot, **(joining_fields(index['fast'], shift, pid, replaced) if own_role else {}),
                'person_id': pid, 'fixed': False, 'id': 'candidate-' + pid, 'shift_id': shift['id']}
    # Only a published duty asks who takes over a role. A draft keeps its own way, the lead and the pairs are edited there;
    # Why compares the seat as it is, and Resolve issues hands over no role.
    asks = own_role and replaced and not best and not retain_assignment
    led, trainees = depends_on(shift['participants'], replaced) if asks else (False, [])
    start, end = aware(shift['start']), aware(shift['end'])
    policy_scope = _shift_policy_scope(index, shift)
    narrow_near = _shift_can_narrow_near(index, shift, policy_scope)
    lead_data = (policy_scope.snapshot(index['fast'], partial=True)[0]
                 if policy_scope is not None else index['fast'])
    if '_leadership_policies' not in lead_data:
        lead_data = dict(lead_data)
        leadership.prepare(lead_data)
    lead_duty = {**shift, 'participants': kept}
    lead_boundaries = None if best else leadership.lead_order_boundaries(lead_data, lead_duty)

    def _lead_failures_for(cand):
        nonlocal lead_boundaries
        if lead_boundaries is None:
            lead_boundaries = leadership.lead_order_boundaries(lead_data, lead_duty)
        return leadership.nomination_failures(lead_data, lead_duty, cand, boundaries=lead_boundaries)
    # Shared cover and capacity only involve sessions overlapping this one; the candidate's own rules use their own duties.
    near = {row['id'] for row in live if times[row['id']][0] < end and start < times[row['id']][1]}
    zone = ZoneInfo(source['organisation']['timezone'])
    local = start.astimezone(zone)
    week_offset = (local.weekday() - week_start_of(source)) % 7
    week_lo = (local - timedelta(days=week_offset)).replace(
        hour=0, minute=0, second=0, microsecond=0,
    )
    week_hi = week_lo + timedelta(days=7)
    # The source may still share its line cache with the retained base index.
    definition = effective_type_definition(index['fast'], shift)
    quota_lo = (start.astimezone(zone) - timedelta(days=1)).date().isoformat()
    quota_hi = (end.astimezone(zone) + timedelta(days=1)).date().isoformat()
    assigned = {p['person_id'] for p in kept} | ({replaced['person_id']} if replaced else set())
    resolution_keys = None
    if finding is not None and replaced is None:
        from packages.domain.feasibility import _comparison_parts
        observations = list(finding_observations({'findings': [finding]}))
        # Pooled cover changes its anchor/affected sessions with focus; this reduced trial cannot certify it.
        if all(f['code'] == 'SCOPED_COVERAGE_GAP' and f['shift_id'] == shift['id']
               and not (f.get('detail') or {}).get('affected_shift_ids') for f in observations) and not any(
                finding['rule_id'] in policy_rule_ids(p) and p['definition']['rule'].get('selection_order')
                for p in index['fast']['policies']):
            # Ordered populations inspect unassigned people's facts too, which this reduced trial omits.
            evidence = [_comparison_parts(f) for f in observations]
            if not any(missing_measure for _, _, _, missing_measure in evidence):
                resolution_keys = {key for key, _, _, _ in evidence}

    named = sorted(set(candidates) - assigned, key=lambda pid: (source['people'][pid]['display_name'].casefold(), pid))
    # Assignment-only evidence is keyed by each person's current duty signature;
    # keep it across replacement pairs while the index remains request-local.
    trial_cache = index.setdefault('replacement_trial_cache', {})
    baseline_session_cache = index.setdefault('replacement_baseline_session_cache', {})
    policy_applies_cache = index['fast'].setdefault('_policy_applies_cache', {})
    baseline = None
    outgoing = {replaced['person_id']} if replaced else set()
    removal_findings = None

    def outgoing_changes():
        """The removed seat changes the outgoing person's rule checks once for every ordinary candidate."""
        nonlocal removal_findings
        if removal_findings is None:
            removal_findings = []
            own = {row['id']: row for pid in outgoing for row, _, _, _ in duties.get(pid, ())}
            if len(own) > 1 and any(p['definition']['rule']['kind'] not in NOT_PERSON_RULES
                                     for p in index['fast']['_counted_policies']):
                # A fixed-window count can only fall, but the violation can move to a different
                # shift. A shift straddling the rota end can change outside_rota and window
                # even when the person's own participation ends earlier.
                workspace = source.get('workspace')
                rota_end = local_midnight(str(workspace['ends_on']), zone.key) if workspace else None
                crosses_end = rota_end is not None and any(times[sid][0] < rota_end < times[sid][1] for sid in own)
                skip_removal = False
                # A run for someone else cannot split here. Keep the ordinary comparison
                # for shared seats, role changes, manual reasons and outside commitments.
                out_pid = replaced['person_id']
                out_mine = duties.get(out_pid, ())
                check_people_on_removal = index.get('removal_check_people')
                fixed_limits_only = (
                    check_people_on_removal is not None and out_pid not in check_people_on_removal
                    and not kept and not replaced.get('supervisor_person_id') and not replaced.get('team_lead')
                    and not any(p.get('override_reason') for _, p, _, _ in out_mine)
                    and not any(r['kind'] == 'external_commitment' for r in rows_of['availability'].get(out_pid, ())))
                if (not crosses_end and (not index.get('has_duty_run_policies', True) or fixed_limits_only)
                        and not index.get('has_rolling_workload_policies', True)
                        and len(outgoing) == 1):
                    out_start, out_end = aware(replaced['start']), aware(replaced['end'])
                    other_mine = [(a, b) for r, p, a, b in out_mine if p['id'] != replaced['id']]
                    if not any(a < out_end and out_start < b for a, b in other_mine):
                        prev_ends = [b for a, b in other_mine if b <= out_start]
                        next_starts = [a for a, b in other_mine if a >= out_end]
                        gap_safe = (not prev_ends or not next_starts
                                    or (min(next_starts) - max(prev_ends)).total_seconds() / 3600
                                    >= index.get('max_rest_travel_hours', 0.0))
                        if gap_safe and fixed_limits_only:
                            skip_removal = True
                        elif gap_safe:
                            out_lo_day = out_start.astimezone(zone).date()
                            out_hi_day = (out_end - timedelta(microseconds=1)).astimezone(zone).date()
                            day_safe = True
                            if index.get('has_consecutive_days_policies', True):
                                for a, b in other_mine:
                                    a_day = a.astimezone(zone).date()
                                    b_day = (b - timedelta(microseconds=1)).astimezone(zone).date()
                                    if a_day <= out_hi_day + timedelta(days=1) and b_day >= out_lo_day - timedelta(days=1):
                                        day_safe = False
                                        break
                            weekend_safe = True
                            wk_policies = index.get('weekend_run_policies') or ()
                            if day_safe and wk_policies:
                                from packages.domain.weekends import presence_weekends
                                if any(presence_weekends([(out_start, out_end)], zone.key, p['definition']['rule'])
                                       for p in wk_policies):
                                    for a, b in other_mine:
                                        a_day = a.astimezone(zone).date()
                                        b_day = (b - timedelta(microseconds=1)).astimezone(zone).date()
                                        if a_day <= out_hi_day + timedelta(days=9) and b_day >= out_lo_day - timedelta(days=9):
                                            weekend_safe = False
                                            break
                            if day_safe and weekend_safe:
                                skip_removal = True
                if not skip_removal:
                    # Keep all their institutional duties and the original rota focus. The exact edit uses the same
                    # person checks. The ordinary trial still checks changes to cover, quotas and other participants.
                    from packages.domain.conditions import EvaluationSnapshot
                    fast = index['fast']

                    def person_findings(shifts):
                        view = (fast.view(_partial={'shifts': set(), 'people': outgoing}, quota_subjects=(),
                                          _reuse_supervision_commitments=True, shifts=shifts)
                                if type(fast) is EvaluationSnapshot else
                                {**fast, '_partial': {'shifts': set(), 'people': outgoing},
                                 'quota_subjects': (), '_reuse_supervision_commitments': True, 'shifts': shifts})
                        checked = evaluate(view, explain_findings=False, trial_cache=trial_cache,
                                           include_fairness_goals=False)
                        return {'findings': [f for f in checked['person_findings'] if f.get('person_id') in outgoing]}

                    before = list(own.values())
                    after = [dict(row, participants=kept) if row['id'] == shift['id'] else row for row in before]
                    before_res = None
                    if len(outgoing) == 1:
                        ob_cache = index.setdefault('replacement_outgoing_before', {})
                        ob_key = (out_pid, index.get('person_version', {}).get(out_pid, 0), len(before))
                        before_res = ob_cache.get(ob_key)
                        if before_res is None:
                            before_res = person_findings(before)
                            ob_cache[ob_key] = before_res
                    else:
                        before_res = person_findings(before)
                    removal_findings = _new_candidate_findings(before_res, person_findings(after))
        return removal_findings

    quota_people = named  # whose quotas the one shared baseline answers for; read once, when a candidate first needs it
    quota_dates = quota_lo, quota_hi
    quota_cache = index.setdefault('replacement_quota_cache', {})
    quota_baseline = None
    quota_facts = index.get('replacement_quota_facts')
    if quota_facts is None:
        quota_facts = {name: index['fast'][name] for name in PERSON_ROWS if name in source}
        quota_facts.update(_person_rows=index['fast']['_person_rows'], _quota_cache=quota_cache)
        if index['fast']['_quota_policies']:
            all_shifts = index['fast']['shifts']
            quota_facts.update(shifts=all_shifts, _date_set_cache=prepare_date_sets(index['fast']),
                               _quota_participant_count=sum(len(row['participants']) for row in all_shifts))
        index['replacement_quota_facts'] = quota_facts

    def _baseline_person_shifts(subject):
        unchanged = {row['id']: row for row, _, _, _ in duties.get(subject, ())}
        return (unchanged[sid] for sid in sorted(unchanged, key=index['order'].__getitem__))

    _inc_balance_ready = False
    _inc_balance_fn = None

    def get_incremental_balance():
        nonlocal _inc_balance_ready, _inc_balance_fn
        if not _inc_balance_ready:
            _inc_balance_ready = True
            _inc_balance_fn = _prepare_incremental_balance_goals(index, shift, kept) if index['balance_goals'] else None
        return _inc_balance_fn

    def _can_use_incremental_balance():
        return index['balance_goals'] and get_incremental_balance() is not None

    def check_quotas(subjects):
        from packages.domain.conditions import EvaluationSnapshot
        fast = index['fast']
        extra = {'quota_subjects': subjects, 'quota_dates': quota_dates,
                 '_quota_cache': quota_cache, '_reuse_supervision_commitments': True,
                 '_staffing_baseline': 'quota_baseline'}
        if not index.get('has_closure_policies'):
            extra['_quota_person_shifts'] = _baseline_person_shifts
        if index['balance_goals'] and not _can_use_incremental_balance():
            extra.update(_include_staffing_goals=True, person_rule_subjects=subjects)
        data = fast.view(**extra) if type(fast) is EvaluationSnapshot else {**fast, **extra}
        return evaluate(data, quota_only=True, quota_goals=True, explain_findings=False, trial_cache=trial_cache)

    def quota_findings(subjects):
        """Share complete observations across candidates in the same window and assignment state."""
        nonlocal quota_baseline
        if best and (not index['balance_goals'] or _can_use_incremental_balance()):
            from packages.domain import quotas as _quotas
            fast = index['fast']
            quotas = fast['_quota_policies']
            q_active = tuple(i for i, p in enumerate(quotas)
                             if p['definition']['rule']['starts_on'] <= quota_hi and quota_lo < p['definition']['rule']['ends_on'])
            q_store = index.setdefault('replacement_person_quota_baseline', {})
            entry = q_store.get(q_active)
            if entry is None:
                all_dept = frozenset(quota_people) | outgoing | {p['person_id'] for p in shift['participants']}
                lazy_seed = (not index.get('has_quota_targets')
                             and index.get('_batch_targets', 0) <= 3
                             and len(all_dept) <= _quotas.MAX_SUBJECTS)
                audience = frozenset(subjects) if lazy_seed else (all_dept | frozenset(subjects))
                checked = check_quotas(audience)
                report = checked['quota_report']
                complete = report is None or report['complete']
                if not complete:
                    q_store[q_active] = {'complete': False}
                    return check_quotas(subjects)
                by_person, standalone, rows_by_pid = defaultdict(list), [], defaultdict(list)
                for observation in finding_observations(checked):
                    if _standalone_balance_finding(observation):
                        standalone.append(observation)
                    else:
                        by_person[observation.get('person_id')].append(observation)
                if report and report.get('rows'):
                    for row in report['rows']:
                        rows_by_pid[row['person_id']].append(row)
                # With no catalogue, evaluate_quotas returns before reading assignments or closure
                # totals. Standalone goals here are already handled by the incremental evaluator.
                # Keep capacity projections, diagnostics and evaluation hooks on the canonical path.
                context = fast.get('quota_context', {})
                assignment_independent = (
                    index.get('_batch_targets', 0) > 1 and not quotas and report is None
                    and not checked['findings'] and not checked.get('rules_note')
                    and not context.get('limit_exceeded')
                    and ('quota_context' not in fast or context.get('complete') is True)
                    and not fast.get('_include_staffing_goals') and not fast.get('operational')
                    and not (fast.get('_series_state_cache') or {}).get('has_capacity_evidence')
                    and '_check_budget' not in fast and '_overlap_witness' not in fast
                )
                entry = q_store[q_active] = {
                    'complete': True, 'people': set(audience), 'dirty': set(),
                    'assignment_independent': assignment_independent,
                    'by_person': by_person, 'standalone': standalone, 'rows_by_pid': rows_by_pid,
                }
            elif not entry['complete']:
                return check_quotas(subjects)
            else:
                subj_set = set(subjects)
                missing = subj_set - entry['people']
                if not entry['assignment_independent']:
                    missing.update(subj_set & entry['dirty'])
                if missing:
                    checked = check_quotas(frozenset(missing))
                    report = checked['quota_report']
                    if report is not None or checked['findings'] or checked.get('rules_note'):
                        entry['assignment_independent'] = False
                    if report is not None and not report['complete']:
                        return checked
                    for pid in missing:
                        entry['by_person'].pop(pid, None)
                        entry['rows_by_pid'].pop(pid, None)
                    for observation in finding_observations(checked):
                        if not _standalone_balance_finding(observation):
                            entry['by_person'][observation.get('person_id')].append(observation)
                    if report and report.get('rows'):
                        for row in report['rows']:
                            entry['rows_by_pid'][row['person_id']].append(row)
                    entry['people'].update(missing)
                    entry['dirty'].difference_update(missing)
            return {'findings': [*entry['standalone'], *(row for pid in (None, *sorted(subjects))
                                                         for row in entry['by_person'].get(pid, ()))],
                    '_plain_findings': True, '_rows_by_pid': entry['rows_by_pid'], '_audience': entry['people']}
        if quota_baseline is None:
            if 'replacement_assignment_signature' not in index:
                index['replacement_assignment_signature'] = index.get('version', 0)
            audience = frozenset(quota_people) | outgoing
            imm_q = (index.get('_immutable_quota_full')
                     if (index.get('version', 0) == 0 and not index.get('_target_overridden')
                         and (not index['balance_goals'] or _can_use_incremental_balance()))
                     else None)
            if imm_q is not None and audience <= imm_q[4]:
                # Filter the immutable full-rota quota baseline to only policies covering `quota_dates`.
                _, f_by_person, f_standalone, f_rows, f_aud = imm_q
                in_win = lambda row: row['starts_on'] <= quota_hi and quota_lo < row['ends_on']
                cov_keys = {(r['policy_id'], r['starts_on'], r['ends_on'], r.get('line_id'), r.get('count_bucket'))
                            for rows in f_rows.values() for r in rows if in_win(r)}
                def _obs_in_win(obs):
                    d = obs.get('detail') or {}
                    s_on, e_on = d.get('starts_on'), d.get('ends_on')
                    if s_on and e_on:
                        return s_on <= quota_hi and quota_lo < e_on
                    if not obs.get('rule_id'):
                        return True
                    return any(k[0] == obs.get('rule_id') for k in cov_keys)
                filt_bp = {pid: [o for o in obs_list if _obs_in_win(o)] for pid, obs_list in f_by_person.items()}
                filt_rows = {pid: [r for r in r_list if in_win(r)] for pid, r_list in f_rows.items()}
                quota_baseline = (True, filt_bp, [o for o in f_standalone if _obs_in_win(o)], filt_rows, f_aud)
            else:
                key = audience, quota_dates, index['replacement_assignment_signature']
                cache = index.setdefault('replacement_quota_baseline', {})
                if key not in cache:
                    checked = check_quotas(audience)
                    report = checked['quota_report']
                    by_person, standalone, rows_by_pid = defaultdict(list), [], defaultdict(list)
                    for observation in finding_observations(checked):
                        if _standalone_balance_finding(observation):
                            standalone.append(observation)
                        else:
                            by_person[observation.get('person_id')].append(observation)
                    if report and report.get('rows'):
                        for row in report['rows']:
                            rows_by_pid[row['person_id']].append(row)
                    cache[key] = (report is None or report['complete'], by_person, standalone, rows_by_pid, audience)
                quota_baseline = cache[key]
        complete, by_person, standalone, *_ = quota_baseline
        if not complete:
            # A report-wide bound can omit rows that are available for the smaller trial audience.
            return check_quotas(subjects)
        return {'findings': [*standalone, *(row for pid in (None, *sorted(subjects)) for row in by_person.get(pid, ()))],
                '_plain_findings': True}

    prepared_session_findings = None

    def with_person_baseline(checked, pid, mine, quota=(), focus_subset=None):
        """Existing findings on the candidate's other duties are not caused by this placement."""
        nonlocal prepared_session_findings
        if prepared_session_findings is None or prepared_session_findings[0] is not checked:
            prepared_session_findings = checked, {
                (_candidate_finding_key(f), f['severity']): f for f in finding_observations(checked)
                if f['code'] not in {'BALANCE_GOAL', 'BALANCE_PAIR'}}
        cache = index.setdefault('replacement_person_baselines', {})
        focus_key = tuple(focus_subset) if focus_subset is not None else None
        key = (pid, index.get('person_version', {}).get(pid, 0), len(mine), focus_key)
        if key not in cache:
            own = {row['id']: row for row, _, _, _ in mine}
            focus_ids = ([sid for sid in focus_subset if sid in own]
                         if focus_subset is not None else list(own))
            from packages.domain.conditions import EvaluationSnapshot
            fast = index['fast']
            extra = {'shifts': list(own.values()), 'focus_ids': focus_ids,
                     'person_rule_subjects': {pid}, 'skip_coverage': True, '_skip_staffing_quota': True,
                     '_allow_session_cache_with_skip_coverage': True, '_reuse_supervision_commitments': True,
                     '_staffing_baseline': 'person_baseline'}
            data = fast.view(**extra) if type(fast) is EvaluationSnapshot else {**fast, **extra}
            cache[key] = (evaluate(data, explain_findings=False, session_cache=baseline_session_cache,
                                   trial_cache=trial_cache, include_fairness_goals=False)
                          if own and focus_ids else {'findings': []})
        findings = {**prepared_session_findings[1], **{
            (_candidate_finding_key(f), f['severity']): f for f in finding_observations(cache[key])
            if f['code'] not in {'BALANCE_GOAL', 'BALANCE_PAIR'}}}
        return {**checked, 'findings': [*findings.values(), *quota]}

    def safety_baseline():
        """One session baseline shared by every candidate, computed once and only when a candidate needs it."""
        nonlocal baseline
        if baseline is None:
            # Keep the replaced seat in the baseline so a lost lead or other session safety
            # fact is visible; candidate trials remain scoped to the candidate's own duties.
            baseline_participants = [dict(row) for row in shift['participants']]
            use_narrow_base = strict_session_safety and narrow_near
            baseline_ids = ((_kept_near_shift_ids(index, shift, baseline_participants)
                             if use_narrow_base else near) | {shift['id']})
            baseline_shifts = _select_live_shifts(
                index, baseline_ids, replace_shift=dict(shift, participants=baseline_participants))
            from packages.domain.conditions import EvaluationSnapshot
            fast = index['fast']
            extra = {'shifts': baseline_shifts, 'focus_ids': [shift['id']],
                     '_skip_staffing_quota': True, 'skip_coverage': False,
                     '_staffing_selection_source': fast,
                     '_supervision_commitments': fast['_supervision_commitments'],
                     '_reuse_supervision_commitments': True,
                     '_staffing_baseline': 'baseline'}
            if policy_scope is not None:
                extra_s = [row for row in baseline_shifts if row['id'] != shift['id']]
                base_snap, _ = policy_scope.snapshot(
                    fast, partial=False, extra_shifts=extra_s, include_quotas=False, include_goals=False)
            else:
                base_snap = fast
            baseline_data = base_snap.view(**extra) if type(base_snap) is EvaluationSnapshot else {**base_snap, **extra}
            # The private marker is test-only instrumentation; validation ignores unknown snapshot keys.
            baseline = evaluate(baseline_data, explain_findings=False, trial_cache=trial_cache,
                                include_fairness_goals=False)
        return baseline

    from packages.domain.conditions import active_rules
    if index.get('active_policy_ids', (None,))[0] is not source:
        # An index lives as long as its rules do: many places on one rota read them once.
        index['active_policy_ids'] = source, {policy['id'] for policy in (
            source['_active_policies'] if '_active_policies' in source
            else active_rules(source['policies'], context=source))}
    active_policy_ids = index['active_policy_ids'][1]
    open_type_id = shift.get('assignment_type_id')
    safety_policies = [
        (policy, rule, rule['kind'],
         rest_required_hours(rule) if rule['kind'] in {'min_rest', 'travel_buffer'} else None,
         named_people(policy['definition']['scope']))
        for policy in index['fast']['policies']
        if policy['id'] in active_policy_ids
        and policy['definition'].get('severity', 'mandatory') == 'mandatory'
        for rule in (policy['definition']['rule'],)
        if rule['kind'] in {'min_rest', 'travel_buffer'}
        or (rule['kind'] == 'forbidden_transition' and forbidden_transition_concerns(rule, open_type_id))
    ]
    local_zone = zone_info(source['organisation']['timezone'])

    # shortcut: retain the full trial when counting rules are active so their independent finding is preserved; remove
    # this fallback when a shared cheap counting precheck exists.
    counting_policies_present = any(policy['definition']['rule']['kind'] in {
        'block_quota', 'max_hours', 'max_duties', 'max_consecutive_days', 'max_consecutive_weekends'}
        and policy['definition'].get('severity', 'mandatory') == 'mandatory'
        for policy in index['fast']['policies'])
    from packages.domain.weekends import presence_weekends
    shift_zone_name = source['organisation']['timezone']
    weekend_policies = [policy for policy in index['fast']['_counted_policies']
                        if policy['id'] in active_policy_ids and policy['definition']['rule']['kind'] == 'max_consecutive_weekends'
                        and policy['definition'].get('severity', 'mandatory') == 'mandatory'
                        and presence_weekends([(start, end)], shift_zone_name, policy['definition']['rule'])] if best else []
    # Session-level safety is strict by default. Person score and Why pass an explicit
    # false value only because their complete placement trials re-add those findings
    # before scoring or presenting the final opportunity.
    strict_session_safety = session_safety

    def cheap_exclusion(pid, mine):
        """Return an early blocker before a candidate reaches the full validator trial."""
        failures = qualification_failures(index['fast'], pid, shift, definition, start, end)
        if failures:
            return failures[0]
        if rotation_blocks(index['fast'], pid, start, end):
            return {'code': 'EXTERNAL_ROTATION'}
        if not available_for_coverage(index['fast'], pid, start, end):
            return {'code': 'UNAVAILABLE'}
        restriction = next(blocking_restrictions(index['fast'], pid, shift, start, end), None)
        if restriction is not None:
            return {'code': 'RESTRICTION', 'rule_id': reported_rule_id(restriction)}
        if any(a < end and start < b for _, _, a, b in mine):
            return {'code': 'TIME_OVERLAP'}
        check_safety = bool(safety_policies) and (best or not counting_policies_present)
        if not check_safety and not weekend_policies:
            return None
        candidate = None
        entries = None
        rest_selected = None

        def candidate_entries():
            nonlocal candidate, entries
            if entries is None:
                candidate = seat_of(pid)
                entries = sorted([*mine, (shift, candidate, start, end)], key=lambda row: (row[2], row[3], row[0]['id']))
            return candidate, entries

        if check_safety:
            shortest_rest_ready = False
            shortest_rest = None
            for policy, rule, kind, required, scoped_people in safety_policies:
                if scoped_people is not None and pid not in scoped_people:
                    continue
                if kind in {'min_rest', 'travel_buffer'}:
                    if not shortest_rest_ready:
                        shortest_rest = shortest_rest_hours(index['fast'], pid, mine, start, end)
                        shortest_rest_ready = True
                    if shortest_rest is None or shortest_rest >= required:
                        continue
                elif not mine:
                    continue
                cand, cand_entries = candidate_entries()
                # A rest, travel or next-day limit may name the other duty of the pair, in this rota or a neighbouring one.
                names = pair_scope(index['fast'], policy, pid)
                if policy['definition'].get('exception_allowed') and not s.safety_rule(policy['definition']):
                    continue  # An exception or a typed reason can answer for the pair: the full check reads both.
                if kind in {'min_rest', 'travel_buffer'}:
                    if kind == 'min_rest':
                        if rest_selected is None:
                            rest_selected, _ = workload_selected(index['fast'], policy, pid, cand_entries)
                        selected = rest_selected
                    else:
                        selected, _ = workload_selected(index['fast'], policy, pid, cand_entries)
                    for gap in workload_gaps(index['fast'], rule, selected, {shift['id']}, names,
                                             policy=policy, pid=pid):
                        if gap['actual_hours'] < gap['required_hours']:
                            previous, current = gap['previous'], gap['current']
                            return {'code': 'MIN_REST' if kind == 'min_rest' else 'TRAVEL_BUFFER',
                                    'rule_id': reported_rule_id(policy), 'start': gap['start'].isoformat(),
                                    'end': gap['end'].isoformat(),
                                    'detail': {'required_hours': gap['required_hours'],
                                               'actual_hours': gap['actual_hours'],
                                               'previous_shift_id': previous['id'],
                                               'next_shift_id': current['id']}}
                else:
                    for i, j in forbidden_transition_pairs(
                            rule, cand_entries, local_zone, {shift['id']}, names,
                            lambda previous, current, policy=policy, pid=pid: pair_matches(
                                index['fast'], policy, pid, previous, current)):
                        (earlier, _, detail_start, _), (later, _, _, detail_end) = cand_entries[i], cand_entries[j]
                        return {'code': 'FORBIDDEN_TRANSITION', 'rule_id': reported_rule_id(policy),
                                'start': detail_start.isoformat(), 'end': detail_end.isoformat(),
                                'detail': {'from_shift_id': earlier['id'], 'to_shift_id': later['id']}}
        for policy in weekend_policies:
            if not policy_applies(index['fast'], policy, pid, shift, start, end):
                continue
            _, cand_entries = candidate_entries()
            selected, _ = workload_selected(index['fast'], policy, pid, cand_entries)
            proposed = list(workload_weekend_violations(
                index['fast'], policy, pid, selected, {shift['id']},
                deciding(index['fast'], policy, pid, cand_entries)))
            if not proposed:
                continue
            key = (pid, policy['id'], repr(policy.get('template_line')), counting_key(policy),
                   index.get('person_version', {}).get(pid, 0), len(mine))
            known = index.setdefault('replacement_weekend_baselines', {})
            if key not in known:
                selected, _ = workload_selected(index['fast'], policy, pid, mine)
                known[key] = {window for window in workload_weekend_violations(
                    index['fast'], policy, pid, selected, {row['id'] for row, _, _, _ in mine},
                    deciding(index['fast'], policy, pid, mine))
                    if not exception_for(index['fast'], policy, pid, window[0], window[1])}
            if any(window not in known[key] and not exception_for(index['fast'], policy, pid, window[0], window[1])
                   for window in proposed):
                return {'code': 'CONSECUTIVE_WEEKENDS', 'rule_id': reported_rule_id(policy)}
        return None

    pairing_trainees = None
    pairing_kept_state = None

    def pairing_blocker(candidate):
        """Skip a best-mode trial only when it provably creates an unpaired trainee obligation."""
        nonlocal pairing_trainees, pairing_kept_state
        from packages.domain.conditions import EvaluationSnapshot
        from packages.domain.validation import (trainee_intervals, rule_coverage_people, qualified_supervisor,
                                                pairing_obligations)
        if not best or not strict_session_safety or not definition.get('supervision'):
            return None
        fast = index['fast']
        if pairing_trainees is None:
            pairing_trainees = []
            for trainee in kept:
                pairing = trainee.get('supervisor_person_id')
                if pairing and (not replaced or pairing != replaced['person_id']):
                    continue
                if holds and trainee['id'] in holds['trainee_ids']:
                    continue  # Supervised by the candidate, whom issues.takes_over found able.
                intervals = trainee_intervals(fast, shift, trainee)
                if intervals:
                    pairing_trainees.append((trainee, intervals))
        if not pairing_trainees:
            return None
        cand_start, cand_end = aware(candidate['start']), aware(candidate['end'])
        full_slot = cand_start == start and cand_end == end
        if full_slot:
            if pairing_kept_state is None:
                kept_target = dict(shift, participants=kept)
                kept_comm = _trial_supervision_commitments(fast, shift, kept)
                kept_data = (fast.view(_supervision_commitments=kept_comm)
                             if type(fast) is EvaluationSnapshot else {**fast, '_supervision_commitments': kept_comm})
                entries = []
                for trainee, intervals in pairing_trainees:
                    for lo, hi in intervals:
                        lo, hi = max(lo, start), min(hi, end)
                        if lo >= hi:
                            continue
                        kept_avail = rule_coverage_people(kept_data, kept_target, lo, hi)
                        if not any(row['person_id'] == trainee['person_id'] for row in kept_avail):
                            continue
                        kept_sups = frozenset(row['person_id'] for row in kept_avail
                                              if qualified_supervisor(kept_data, kept_target, row, lo, hi))
                        entries.append((trainee, lo, hi, kept_sups))
                pairing_kept_state = (entries, {})
            entries, kept_only_cache = pairing_kept_state
            if not entries:
                return None
            existing_by_trainee = None
            target = None
            data = None
            for trainee, lo, hi, kept_sups in entries:
                # Candidate already passed cheap_exclusion (no overlap on [start, end]); fast-reject non-supervisors.
                cand_is_sup = qualified_supervisor(fast, shift, candidate, lo, hi)
                if cand_is_sup:
                    if target is None:
                        target = dict(shift, participants=kept + [candidate])
                        sup_comm = _trial_supervision_commitments(fast, shift, target['participants'])
                        data = (fast.view(_supervision_commitments=sup_comm)
                                if type(fast) is EvaluationSnapshot else {**fast, '_supervision_commitments': sup_comm})
                    cand_avail = rule_coverage_people(data, dict(shift, participants=[candidate]), lo, hi)
                    cand_is_sup = bool(cand_avail and qualified_supervisor(data, target, cand_avail[0], lo, hi))
                if not cand_is_sup:
                    cache_key = (trainee['id'], lo, hi)
                    if cache_key not in kept_only_cache:
                        if target is None:
                            target = dict(shift, participants=kept + [candidate])
                            sup_comm = _trial_supervision_commitments(fast, shift, target['participants'])
                            data = (fast.view(_supervision_commitments=sup_comm)
                                    if type(fast) is EvaluationSnapshot else {**fast, '_supervision_commitments': sup_comm})
                        obligations = [(message, policy) for message, policy in pairing_obligations(
                            data, target, trainee, set(kept_sups), lo, hi, data['_counted_policies'])
                            if policy is None or policy['definition'].get('severity', 'mandatory') == 'mandatory']
                        if not obligations:
                            kept_only_cache[cache_key] = None
                        else:
                            if existing_by_trainee is None:
                                existing_by_trainee = defaultdict(set)
                                for f in finding_observations(safety_baseline()):
                                    if f['code'] == 'SUPERVISION_PAIRING':
                                        existing_by_trainee[f.get('person_id')].add(f.get('rule_id'))
                            existing = existing_by_trainee[trainee['person_id']]
                            citations = ((message, reported_rule_id(policy) if policy else None)
                                         for message, policy in obligations)
                            new_ob = next(((message, rule_id) for message, rule_id in citations
                                           if rule_id not in existing), None)
                            kept_only_cache[cache_key] = None if new_ob is None else {
                                'code': 'SUPERVISION_PAIRING', 'severity': 'error', 'rule_id': new_ob[1],
                                'message': new_ob[0], 'person_id': trainee['person_id'], 'shift_id': shift['id'],
                                'start': lo.isoformat(), 'end': hi.isoformat()}
                    cached_blocker = kept_only_cache[cache_key]
                    if cached_blocker is not None:
                        return cached_blocker
                    continue
                supervisor_ids = set(kept_sups) | {candidate['person_id']}
                obligations = [(message, policy) for message, policy in pairing_obligations(
                    data, target, trainee, supervisor_ids, lo, hi, data['_counted_policies'])
                    if policy is None or policy['definition'].get('severity', 'mandatory') == 'mandatory']
                if not obligations:
                    continue
                if existing_by_trainee is None:
                    existing_by_trainee = defaultdict(set)
                    for f in finding_observations(safety_baseline()):
                        if f['code'] == 'SUPERVISION_PAIRING':
                            existing_by_trainee[f.get('person_id')].add(f.get('rule_id'))
                existing = existing_by_trainee[trainee['person_id']]
                citations = ((message, reported_rule_id(policy) if policy else None) for message, policy in obligations)
                new_obligation = next(((message, rule_id) for message, rule_id in citations if rule_id not in existing), None)
                if new_obligation is None:
                    continue
                message, rule_id = new_obligation
                return {'code': 'SUPERVISION_PAIRING', 'severity': 'error', 'rule_id': rule_id,
                        'message': message, 'person_id': trainee['person_id'], 'shift_id': shift['id'],
                        'start': lo.isoformat(), 'end': hi.isoformat()}
            return None
        target = dict(shift, participants=kept + [candidate])
        sup_comm = _trial_supervision_commitments(fast, shift, target['participants'])
        data = fast.view(_supervision_commitments=sup_comm) if type(fast) is EvaluationSnapshot else {**fast, '_supervision_commitments': sup_comm}
        for trainee, intervals in pairing_trainees:
            for lo, hi in intervals:
                lo, hi = max(lo, cand_start), min(hi, cand_end)
                if lo >= hi:
                    continue
                available = rule_coverage_people(data, target, lo, hi)
                if not any(row['person_id'] == trainee['person_id'] for row in available):
                    continue
                supervisor_ids = {row['person_id'] for row in available if qualified_supervisor(data, target, row, lo, hi)}
                obligations = [(message, policy) for message, policy in pairing_obligations(
                    data, target, trainee, supervisor_ids, lo, hi, data['_counted_policies'])
                    if policy is None or policy['definition'].get('severity', 'mandatory') == 'mandatory']
                if not obligations:
                    continue
                existing = {f.get('rule_id') for f in finding_observations(safety_baseline())
                            if f['code'] == 'SUPERVISION_PAIRING' and f.get('person_id') == trainee['person_id']}
                citations = ((message, reported_rule_id(policy) if policy else None) for message, policy in obligations)
                new_obligation = next(((message, rule_id) for message, rule_id in citations if rule_id not in existing), None)
                if new_obligation is None:
                    continue  # Existing or interval-sensitive obligations retain the full covered comparison.
                message, rule_id = new_obligation
                return {'code': 'SUPERVISION_PAIRING', 'severity': 'error', 'rule_id': rule_id,
                        'message': message,
                        'person_id': trainee['person_id'], 'shift_id': shift['id'],
                        'start': lo.isoformat(), 'end': hi.isoformat()}
        return None

    arranged = {}  # per trainee who comes: each supervisor they can get, with the others as they are then
    unproven = set()  # whose trainees have too many combinations to say that none works: they stay on offer

    def handing_over(candidate=None):
        """Who takes the lead and the trainees if this person comes: they do where they may, else somebody already here.
        Without a candidate nobody comes.

        Returns the other seats and the candidate as they are then, and the answer for the list: per role everybody who
        may take it, and the one it goes to unless the coordinator chooses (None: they have to, or nobody can)."""
        comes = [candidate] if candidate else []
        pid = candidate and candidate['person_id']
        def person(ident):
            return {'person_id': ident, 'display_name': source['people'][ident]['display_name']}
        def taker(able):
            rows = [person(ident) for ident in sorted(able, key=lambda ident: (
                ident != pid, source['people'][ident]['display_name'].casefold(), ident))]
            return rows, pid if pid in able else rows[0]['person_id'] if len(rows) == 1 else None
        seats, answer = kept, {}
        if led and not leadership.still_led(lead_data, {**shift, 'participants': [*kept, *comes]}):
            others = [p for p in kept if not p.get('team_lead')]
            needed, able = leadership.has_rule(lead_data, shift), set()
            for seat in (*comes, *others):
                duty = {**shift, 'participants': [p for p in (*kept, *comes) if p is not seat]}
                failures = leadership.nomination_failures(lead_data, duty, seat, boundaries=leadership.lead_order_boundaries(lead_data, duty))
                if not needed and {f['code'] for f in failures} == {'LEAD_NOT_ENABLED'}:  # no rule at all: whoever is there
                    failures = [*attendance_blockers(lead_data, shift, definition, seat['person_id'], start, end)]
                if not failures and leadership.enough_leads(  # may lead, and is there whenever a lead is needed
                        lead_data, {**shift, 'participants': [*duty['participants'], {**seat, 'team_lead': True}]}, before=shift):
                    able.add(seat['person_id'])
            choices, chosen = taker(able)
            if not needed:
                # Nobody has to be named and nobody is, unless the coordinator wants a lead.
                answer['team_lead'] = {'choices': choices, 'person_id': None, 'optional': True}
            else:
                answer['team_lead'] = {'choices': choices, 'person_id': chosen}
                trial = chosen or next((row['person_id'] for row in choices), None)
                seats, comes = hand_over(seats, trial, {}), hand_over(comes, trial, {})
        if trainees:
            unnamed = dict.fromkeys(trainees)
            # Whoever comes as a trainee needs a supervisor from the same places, so all of them are decided together.
            joins = [pid] if comes and trainee_intervals(index['fast'], shift, comes[0]) else []
            plan = pairings(index, shift, hand_over([*seats, *comes], None, unnamed), [*trainees, *joins], first=pid)
            if joins:
                arranged[pid] = {}
                for named in plan['works']:
                    if named[pid]:
                        arranged[pid].setdefault(named[pid], hand_over(seats, None, {ident: named[ident] for ident in trainees}))
                untried = [] if plan['complete'] else [able for able in plan['pools'][pid] if able not in arranged[pid]]
                arranged[pid].update(dict.fromkeys(untried, hand_over(seats, None, unnamed)))
                if supervisor_person_id in untried:
                    unproven.add(pid)
            theirs = supervisor_person_id if supervisor_person_id in arranged.get(pid, ()) else None
            works = [named for named in plan['works'] if not theirs or named[pid] == theirs]
            on_offer, pairs = offered(plan, [*trainees, *joins], works)  # with one more place for whoever comes
            fits, rows = works, []
            for ident in trainees:
                able = {named[ident] for named in fits} - {None}
                only = able if plan['complete'] else on_offer[ident]
                chosen = pid if pid in able else next(iter(only)) if len(only) == 1 else None
                fits = [named for named in fits if chosen in (None, named[ident])]
                rows.append({**person(ident), 'choices': [person(able) for able in on_offer[ident]], 'supervisor_person_id': chosen})
            answer['supervision'] = rows
            if pairs:
                answer['pairs'] = pairs
            if not plan['works']:
                unproven.add(pid)
            trial = fits[0] if fits else unnamed
            seats = hand_over(seats, None, {ident: trial[ident] for ident in trainees})
        return seats, comes[0] if comes else None, answer

    if nobody is not None and trainees:
        left = handing_over()[2]
        nobody.update({key: left[key] for key in ('supervision', 'pairs') if key in left})

    mandatory_rules = any(p['definition'].get('severity', 'mandatory') == 'mandatory' for p in index['fast']['policies'])
    without_anyone = None  # this session before anybody is added: the same for the whole list, so checked once
    has_active_quotas = bool(
        index['fast']['_quota_policies']
        and any(p['definition']['rule']['starts_on'] <= quota_hi and quota_lo < p['definition']['rule']['ends_on']
                for p in index['fast']['_quota_policies']))
    kept_near_base = (_kept_near_shift_ids(index, shift, kept)
                      if strict_session_safety and narrow_near else near)
    quota_skip_ctx = None

    def _init_quota_skip_ctx(seed_pid):
        nonlocal quota_skip_ctx
        if quota_skip_ctx is None:
            from packages.domain.conditions import has_session_lines
            covering = [p for p in index['fast']['_quota_policies']
                        if p['definition']['rule']['starts_on'] <= quota_hi and quota_lo < p['definition']['rule']['ends_on']]
            if (not covering
                    or any(p['definition']['rule']['comparison'] not in ('maximum', 'minimum')
                           or p['definition']['rule']['metric'] not in ('duties', 'hours', 'reserved_hours', 'session_units')
                           or p['definition']['rule'].get('exclude_fixed_schedule')
                           or p['definition']['rule'].get('adjust_mode')  # one duty more can lower the number itself
                           or has_session_lines(p.get('_count_scope', p['definition']['scope']).get('conditions'), {'person_ids'})
                           for p in covering)):
                quota_skip_ctx = False
            else:
                q_res = quota_findings({seed_pid})
                rows_by_pid, audience = ((q_res.get('_rows_by_pid'), q_res.get('_audience')) if best
                                         else ((quota_baseline[3], quota_baseline[4])
                                               if quota_baseline is not None and quota_baseline[0] else (None, None)))
                if rows_by_pid is None or audience is None:
                    quota_skip_ctx = False
                else:
                    sh_h = (end - start).total_seconds() / 3600.0
                    max_add = {'duties': 1.0, 'hours': sh_h, 'reserved_hours': sh_h,
                               'session_units': max(0.0, float(definition.get('session_units', 1)))}
                    quota_skip_ctx = (rows_by_pid, audience, max_add, covering,
                                      any(p['definition']['rule']['metric'] in ('hours', 'reserved_hours') for p in covering),
                                      all(p['definition']['rule']['comparison'] == 'maximum' for p in covering), {})
        return quota_skip_ctx

    def quota_safe_for(pid, candidate_seat, mine=()):
        if (not has_active_quotas or index.get('has_quota_targets') or index.get('has_closure_policies')
                or candidate_seat.get('segments') or not (start < end)
                or pid in index.get('quota_dirty_people', ())):
            return False
        ctx = _init_quota_skip_ctx(pid)
        if not ctx:
            return False
        rows_by_pid, audience, max_add, _, has_hr, _, _ = ctx
        if has_hr and include_reason_short and any(a < end and start < b for _, _, a, b in mine):
            return False
        if pid not in audience:
            if not best:
                return False
            quota_findings({pid})
            if pid not in audience:
                return False
        return all(row['status'] != 'unresolved'
                   and (row['comparison'] != 'maximum'
                        or (row['status'] == 'met' and row['actual'] + max_add[row['metric']] <= row['amount'] - 1e-6))
                   for row in rows_by_pid.get(pid, ()))

    def _single_shift_quota_report(pid, target_shift, candidate_seat):
        if not quota_skip_ctx:
            return None
        rows_by_pid, _, _, covering, _, _, pol_meta = quota_skip_ctx
        pid_rows = rows_by_pid.get(pid)
        if not pid_rows:
            return None
        from packages.domain import quotas as _quotas
        from packages.domain.validation import category_scope_ids
        fast, dept = index['fast'], index['fast']['workspace']['department_id']
        shift_counts = (fast['types'][target_shift['assignment_type_id']]['department_id'] == dept
                        and _quotas.counts_in_workload_targets(fast, target_shift, policies=()))
        if shift_counts and not pol_meta:
            tz_name = fast['organisation']['timezone']
            for p in covering:
                rule = p['definition']['rule']
                tline = p.get('template_line') or {}
                p_id = p['id'] if fast.get('_quota_evaluation_ids') else _quotas._quota_source_identity(p)[1]
                k = (p_id, rule['starts_on'], rule['ends_on'], tline.get('line'), tline.get('id'),
                     tline.get('slot'), rule['comparison'], rule['metric'], p.get('count_bucket'))
                cats = category_scope_ids(p['definition']['scope'])
                members = [mr for mr in fast['memberships'] if mr['department_id'] == dept
                           and _quotas.membership_overlaps(mr, rule['starts_on'], rule['ends_on'])
                           and (not cats or mr['category_id'] in cats)]
                pol_meta[k] = (p, members, *_quotas.period_bounds(p, tz_name))
        out_rows = []
        for row in pid_rows:
            if not shift_counts or row.get('actual') is None or row.get('amount') is None:
                out_rows.append(row)
                continue
            k = (row['policy_id'], row['starts_on'], row['ends_on'], row.get('line'), row.get('line_id'),
                 row.get('slot'), row.get('comparison'), row.get('metric'), row.get('count_bucket'))
            meta = pol_meta.get(k)
            if meta is None:
                out_rows.append(row)
                continue
            contrib = _quotas.quota_contribution(fast, meta[0], pid, target_shift, candidate_seat, meta[1], meta[2], meta[3])
            if contrib is None:
                out_rows.append(row)
                continue
            m_name = row['metric']
            delta = (1.0 if contrib['duty'] else 0.0) if m_name == 'duties' else (
                _quotas.union_hours(contrib['intervals']) if m_name in ('hours', 'reserved_hours')
                else contrib['session_units'] if m_name == 'session_units' else 0.0)
            new_actual = round(row['actual'] + delta, 4)
            out_rows.append({**row, 'actual': new_actual, 'difference': round(new_actual - row['amount'], 4)})
        return {'rows': out_rows}

    outgoing_quota_state = None

    def outgoing_quota_delta():
        """Evaluate the outgoing person's post-removal quotas once per shift when targets/completeness allow splitting."""
        nonlocal outgoing_quota_state
        if outgoing_quota_state is None:
            if (not replaced or not has_active_quotas or index.get('has_quota_targets')
                    or index.get('has_closure_policies')):
                outgoing_quota_state = False
            else:
                from packages.domain.conditions import EvaluationSnapshot
                fast = index['fast']
                base_out = quota_findings(outgoing)
                if not _quotas_complete(base_out):
                    outgoing_quota_state = False
                else:
                    # Removing a duty can only reduce actuals: when all covering quotas are pure maximums
                    # with complete resolved baselines, removal can never add or worsen any BLOCK_QUOTA finding.
                    out_pid = replaced['person_id']
                    ctx = _init_quota_skip_ctx(out_pid)
                    if (ctx and ctx[5] and not include_reason_short
                            and out_pid in ctx[1]
                            and all(r['status'] != 'unresolved' for r in ctx[0].get(out_pid, ()))):
                        outgoing_quota_state = (True, [], None)
                        return outgoing_quota_state
                    def out_person_shifts(subject):
                        unchanged = {row['id']: row for row, _, _, _ in duties.get(subject, ()) if row['id'] != shift['id']}
                        return (unchanged[sid] for sid in sorted(unchanged, key=index['order'].__getitem__))

                    extra = {'quota_subjects': outgoing, 'quota_dates': quota_dates,
                             '_quota_cache': quota_cache, '_reuse_supervision_commitments': True,
                             '_quota_person_shifts': out_person_shifts,
                             '_quota_participant_count': quota_facts['_quota_participant_count']}
                    if '_date_set_cache' in quota_facts:
                        extra['_date_set_cache'] = quota_facts['_date_set_cache']
                    out_view = fast.view(**extra) if type(fast) is EvaluationSnapshot else {**fast, **extra}
                    out_after = evaluate(out_view, quota_only=True, quota_goals=True,
                                         explain_findings=False, trial_cache=trial_cache)
                    if not _quotas_complete(out_after):
                        outgoing_quota_state = False
                    else:
                        out_new = _new_candidate_findings(base_out, out_after)
                        outgoing_quota_state = (True, out_new, out_after.get('quota_report'))
        return outgoing_quota_state

    excluded_focus_view = None
    # Keep setup local to one frozen slot, focus and location/resource snapshot.
    # Capacity-slot projections may change which sessions are live with a new seat.
    excluded_setup = ({} if shift.get('series_state_frozen') and not (own_role or holds or retain_assignment)
                      and not (index['fast'].get('_series_state_cache') or {}).get('has_capacity_evidence') else None)
    from packages.domain.recurrence import series_definition as _series_def
    _shift_hours = max(0.0, (end - start).total_seconds() / 3600.0)
    _tight_max_policies = ()
    _tight_workload_policies = ()
    _can_fast_ineligible = False
    if (policy_scope is not None
            and not holds and not retain_assignment
            and not policy_scope.shift_has_cross_session_cover
            and not policy_scope.shift_has_handover
            and not policy_scope.shift_has_weekly_spread
            and not policy_scope.shift_has_global_alloc
            and not _series_def(shift).get('usual_assignees_fixed')
            and not definition.get('extra_cover')
            and not slot.get('segments') and not slot.get('overtime')
            and slot.get('start') == shift['start'] and slot.get('end') == shift['end']
            and all(r.get('maximum') is None or len(kept) + 1 <= r['maximum']
                    for r in definition['requirements'])
            and not any(p['definition']['rule']['kind'] == 'staffing_combinations'
                        for _, p in policy_scope.session_matching)
            and not any(p['definition']['rule'].get('companion_count') == 'supervisor'
                        or p['definition']['rule'].get('group_by') == 'supervisor'
                        for _, p in policy_scope.partial_always)):
        _tight_max_policies = tuple(
            p for _, p in policy_scope.session_matching
            if p['definition']['rule']['kind'] == 'maximum_participants'
            and (p['definition']['rule'].get('maximum') is None
                 or len(kept) + 1 > p['definition']['rule']['maximum'])
        )
        _tight_workload_policies = tuple(
            p for _, p in (*policy_scope.workload_matching, *policy_scope.partial_always)
            if ((rk := p['definition']['rule']['kind']) == 'max_duties'
                and (p['definition']['rule'].get('maximum') or 0) < 1)
            or (rk == 'max_hours' and (p['definition']['rule'].get('hours') or 0) < _shift_hours)
        )
        _fast_shift_restrictions = tuple(
            (p, named_people(p['definition']['scope']))
            for _, p in policy_scope.partial_always
            if p['definition']['rule']['kind'] == 'restriction'
        )
        _can_fast_ineligible = True

    def _fast_ineligible_findings(pid, candidate_seat):
        """Exact `NOT_ELIGIBLE` finding for an unqualified candidate with no duties, absences,
        external commitments, restrictions, trainee status, or tight capacity/workload caps;
        returns None to fall back."""
        from packages.domain.validation import (
            INELIGIBLE_DUTY_MESSAGE, applicable_restriction_intervals, not_eligible_message,
            person_rows, qualification_evidence_state, remediation_type_for, required_programme_names,
        )
        fast = index['fast']
        q_failures = qualification_failures(fast, pid, shift, definition, start, end)
        if not q_failures:
            return None
        if definition.get('supervision') and is_trainee(fast, definition['supervision'], candidate_seat, start, end, shift):
            return None
        if rotation_blocks(fast, pid, start, end) or not available_for_coverage(fast, pid, start, end):
            return None
        if any(row.get('kind') == 'external_commitment' for row in person_rows(fast, 'availability', pid)):
            return None
        if any((named is None or pid in named)
               and next(iter(applicable_restriction_intervals(fast, p, pid, shift, start, end)), None) is not None
               for p, named in _fast_shift_restrictions):
            return None
        if _tight_max_policies and any(policy_applies(fast, p, pid, shift, start, end) for p in _tight_max_policies):
            return None
        if _tight_workload_policies and any(policy_applies(fast, p, pid, shift, start, end) for p in _tight_workload_policies):
            return None
        message = INELIGIBLE_DUTY_MESSAGE
        extra = {'qualification_failures': list(dict.fromkeys(f['code'] for f in q_failures))}
        prog_failure = next((f for f in q_failures if f['code'] == 'PROGRAMME_MISSING'), None)
        if prog_failure:
            prog_ids = list(dict.fromkeys(prog_failure.get('programme_ids') or ()))
            if prog_ids:
                extra['programme_ids'] = prog_ids
                prog_names = required_programme_names(
                    fast, prog_ids, department_id=prog_failure.get('department_id'))
                if prog_names:
                    extra['required_programme_names'] = prog_names
            if specific := not_eligible_message(extra):
                message = specific
        evidence_state = ('confirmed_ineligible' if any(
            qualification_evidence_state(fast, pid, shift, f) == 'confirmed_ineligible'
            for f in q_failures) else 'unknown')
        return [{
            'code': 'NOT_ELIGIBLE', 'severity': 'error', 'rule_id': None, 'rule_version': None,
            'remediation_type': remediation_type_for('NOT_ELIGIBLE', detail=extra),
            'message': message, 'shift_id': shift['id'], 'person_id': pid,
            'start': shift['start'], 'end': shift['end'], 'detail': extra,
            'evidence_state': evidence_state,
        }]

    def check(pid, mine, week, hours, exclusion=None, *, cover=False):
        def explained(row, report=None):
            if 'findings' in row:
                row = {**row, 'findings': reason_rows(row['findings'])}
            if pid in unproven:
                findings = [f for f in row['findings'] if f['code'] not in PAIRING_CODES or f.get('person_id') not in trainees]
                row = {**row, 'findings': findings, 'status': candidate_status(findings)}
            if not include_reason_short:
                return {**row, **candidate_reasons(row['findings'])} if 'findings' in row else row
            return {**row, 'lead_failures': lead_failures, 'reason_short': candidate_reason_short(row, (report or {}).get('rows', []),
                timezone=source['organisation']['timezone'], types=source.get('types'))}
        def reason(finding):
            from packages.domain.validation import remediation_type_for
            row = {'code': finding['code'], 'kind': REASON_KIND.get(finding['code'], 'RULE'),
                   'severity': finding['severity'], 'rule_id': finding['rule_id'],
                   'rule_version': finding.get('rule_version'),
                   'remediation_type': finding.get('remediation_type') or remediation_type_for(
                       finding['code'], detail=finding.get('detail')),
                   'message': blocker_text('TIME_OVERLAP') if finding['code'] == 'TIME_OVERLAP' else finding['message'],
                   'detail': finding.get('detail'), 'start': finding['start'], 'end': finding['end']}
            # Keep session-only identity and bind displaced-person workload findings to their owner.
            subject = finding.get('person_id')
            if subject != pid or _quota_finding(finding) or _standalone_balance_finding(finding):
                row.update(person_id=subject, shift_id=finding.get('shift_id'))
            return row
        person = source['people'][pid]
        prev = [d[3] for d in mine if d[3] <= start]
        nxt = [d[2] for d in mine if d[2] >= end]
        candidate = {**seat_of(pid),
                     'supervisor_person_id': replaced.get('supervisor_person_id') if retain_assignment and replaced else None,
                     'team_lead': bool(holds and holds['team_lead'] or retain_assignment and replaced and replaced.get('team_lead')),
                     'id': 'candidate-' + pid + ('-in-place' if holds else ''), 'shift_id': shift['id']}
        lead_failures = None if best else _lead_failures_for(candidate)
        candidate_participants = [{**p, 'supervisor_person_id': pid} if holds and p['id'] in holds['trainee_ids'] else p for p in kept] + [candidate]
        info = {'person_id': pid, 'display_name': person['display_name'], 'rota_hours': round(hours, 1), 'week_hours': round(week, 1),
                'rest_before_hours': round((start - max(prev)).total_seconds() / 3600, 1) if prev else None,
                'rest_after_hours': round((min(nxt) - end).total_seconds() / 3600, 1) if nxt else None,
                'can_lead': False if best else not lead_failures}
        if finding is not None:
            info['resolves'] = None
        if exclusion is not None and (prohibits_override is None or prohibits_override(pid, {
                'severity': 'error', 'kind': REASON_KIND.get(exclusion['code'], 'RULE'), **exclusion})):
            # Can't come into question, so there is no full trial. Where a mandatory rule or a full session can add a reason,
            # only this session and their own duties are checked; elsewhere their records say it all.
            if mandatory_rules or any(r.get('maximum') is not None and len(kept) >= r['maximum']
                                                for r in definition['requirements']):
                fast_found = (_fast_ineligible_findings(pid, candidate)
                              if (_can_fast_ineligible and not mine
                                  and REASON_KIND.get(exclusion['code'], 'RULE') == 'NOT ELIGIBLE')
                              else None)
                if fast_found is not None:
                    found = fast_found
                else:
                    nonlocal without_anyone, excluded_focus_view
                    from packages.domain.conditions import EvaluationSnapshot
                    if excluded_focus_view is None:
                        fast = index['fast']
                        excluded_focus_view = (fast.view(focus_ids=[shift['id']])
                                               if type(fast) is EvaluationSnapshot else {**fast, 'focus_ids': [shift['id']]})
                    if without_anyone is None:
                        without_anyone = pairing_check(index, excluded_focus_view, shift, kept, (),
                                                       policy_scope=policy_scope, excluded_setup=excluded_setup)
                    found = _new_candidate_findings(without_anyone, pairing_check(
                        index, excluded_focus_view, shift, candidate_participants, {pid},
                        policy_scope=policy_scope, excluded_setup=excluded_setup))
            else:
                from packages.domain.validation import programme_missing_message, required_programme_names
                q_failures = qualification_failures(index['fast'], pid, shift, definition, start, end)
                prog_failure = next((f for f in q_failures if f['code'] == 'PROGRAMME_MISSING'), None)
                prog_ids = list(dict.fromkeys((prog_failure or {}).get('programme_ids') or ()))
                prog_names = (required_programme_names(
                    index['fast'], prog_ids, department_id=prog_failure.get('department_id'))
                    if prog_failure and prog_ids else [])
                codes = [f['code'] for f in q_failures]
                codes += [code for code, *_ in attendance_blockers(index['fast'], shift, definition, pid, start, end) if code != 'NOT_ELIGIBLE']
                codes += ['TIME_OVERLAP'] if any(a < end and start < b for _, _, a, b in mine) else []
                found = []
                for code in dict.fromkeys(codes):
                    if code == 'PROGRAMME_MISSING':
                        msg = programme_missing_message(prog_names)
                        fdetail = ({**({'programme_ids': prog_ids} if prog_ids else {}),
                                    **({'required_programme_names': prog_names} if prog_names else {})} or None)
                    else:
                        msg = exclusion_text(code)
                        fdetail = None
                    found.append({'code': code, 'severity': 'error', 'rule_id': None, 'message': msg, 'person_id': pid,
                                  'start': shift['start'], 'end': shift['end'], **({'detail': fdetail} if fdetail else {})})
            first = REASON_KIND.get(exclusion['code'], 'RULE')  # their own reason leads
            return explained({**info, 'status': 'blocked', 'fills': False,
                              'findings': sorted(map(reason, found), key=lambda f: f['kind'] != first)})
        seats = kept
        if led or trainees:
            seats, candidate, handed = handing_over(candidate)
            candidate_participants = seats + [candidate]
            if handed:
                info['handover'] = handed
        before = [d[0]['id'] for d in mine if d[0]['start'] < shift['start']][-1:]
        after = [d[0]['id'] for d in mine if d[0]['start'] > shift['start']][:1]
        own = {d[0]['id'] for d in mine}
        use_narrow_keep = strict_session_safety and narrow_near
        seat_near = (kept_near_base if seats is kept
                     else _kept_near_shift_ids(index, shift, seats) if use_narrow_keep else near)
        keep = _select_live_shifts(index, (seat_near if use_narrow_keep else near) | own | {shift['id']})
        people = {pid} | {p['person_id'] for row in keep for p in row['participants']}
        subjects = {pid} | outgoing
        quota_scope = {'quota_subjects': subjects, 'quota_dates': quota_dates, '_quota_cache': quota_cache}
        inc_balance = get_incremental_balance()
        planned = supervision_plan(index, shift, seats, candidate, info, selected=supervisor_person_id, arranged=arranged.get(pid),
                                   retain=retain_assignment, resolution_keys=resolution_keys, require_proposal=best,
                                   quota_scope=quota_scope, check_quota_baseline=quota_findings,
                                   incremental_balance=inc_balance, quota_safe_fn=quota_safe_for,
                                   policy_scope=policy_scope)
        if planned is not None:
            return explained(planned)
        blocker = pairing_blocker(candidate)
        if blocker is not None:
            return explained({**info, 'status': candidate_status([blocker]), 'fills': False, 'findings': [reason(blocker)]})
        target = dict(shift, participants=candidate_participants)
        # Split outgoing quota evaluation once per shift when targets/completeness allow it.
        split_out = outgoing_quota_delta() if replaced else False
        eval_quota_subjects = {pid} if split_out else subjects
        skip_pid_quota = (eval_quota_subjects == {pid} and quota_safe_for(pid, candidate, mine))
        eval_quota_scope = {'quota_subjects': () if skip_pid_quota else eval_quota_subjects,
                            'quota_dates': quota_dates, '_quota_cache': quota_cache}
        # Proration needs all scheduled days, and replacement counts also need the outgoing person's other duties.
        quota_source = None
        if has_active_quotas and not skip_pid_quota:
            if '_date_set_cache' not in quota_facts:
                all_shifts = index['fast']['shifts']
                quota_facts.update(shifts=all_shifts, _date_set_cache=prepare_date_sets(index['fast']),
                                   _quota_participant_count=sum(len(row['participants']) for row in all_shifts))

            def quota_person_shifts(subject):
                # The placement changes attendance, while proration still reads the complete session plan.
                unchanged = {row['id']: row for row, _, _, _ in duties.get(subject, ()) if row['id'] != shift['id']}
                if subject == pid and target['id'] in index['order']:
                    unchanged[target['id']] = target
                return (unchanged[sid] for sid in sorted(unchanged, key=index['order'].__getitem__))

            quota_source = {**quota_facts, '_quota_person_shifts': quota_person_shifts,
                            '_quota_participant_count': quota_facts['_quota_participant_count'] + int(replaced is None)}
        want_trial_goals = ((index['balance_goals'] and inc_balance is None)
                            or index.get('has_quota_targets', False))
        can_single_pass = (
            strict_session_safety
            and (not index['balance_goals'] or inc_balance is not None)
            and narrow_near
            and ((not before and not after)
                 or policy_scope is None
                 or not policy_scope.shift_has_sup_continuity)
        )
        if can_single_pass:
            from packages.domain.conditions import EvaluationSnapshot
            fast = index['fast']
            candidate_commitments = _trial_supervision_commitments(fast, shift, candidate_participants)
            extra = {**eval_quota_scope, 'focus_ids': [shift['id'], *before, *after], 'person_rule_subjects': {pid},
                     'skip_coverage': False, '_person_dates_cache': index['dates'],
                     '_fair_share_eligibility_policies': fast['policies'],
                     '_policy_applies_cache': policy_applies_cache, '_staffing_selection_source': fast,
                     '_supervision_commitments': candidate_commitments, '_reuse_supervision_commitments': True,
                     'shifts': [target if row['id'] == shift['id'] else row for row in keep]}
            if policy_scope is not None:
                extra_s = [row for row in keep if row['id'] != shift['id']]
                trial_snap, trial_pols = policy_scope.snapshot(
                    fast, partial=False, extra_shifts=extra_s,
                    include_quotas=(has_active_quotas and not skip_pid_quota),
                    include_goals=want_trial_goals)
            else:
                trial_snap, trial_pols = fast, fast['policies']
            trial_data = trial_snap.view(**extra) if type(trial_snap) is EvaluationSnapshot else {**trial_snap, **extra}
            base_quota = (quota_findings(eval_quota_subjects)
                          if not skip_pid_quota else {'findings': [], '_plain_findings': True})
            s_base = safety_baseline()
            trial = evaluate(trial_data, quota_source=quota_source,
                             explain_findings=False, session_cache=_session_cache_for(index, trial_pols),
                             trial_cache=trial_cache, include_fairness_goals=want_trial_goals,
                             session_focus={shift['id']})
            base_rows = [*finding_observations(s_base), *finding_observations(base_quota)]
            new = _new_candidate_findings({'findings': base_rows, '_plain_findings': True}, trial)
            if new and mine and any(f.get('person_id') == pid and not _quota_finding(f) for f in new):
                same_start = [d[0]['id'] for d in mine if d[0]['start'] == shift['start']]
                baseline = with_person_baseline(s_base, pid, mine, finding_observations(base_quota),
                                                focus_subset=[*before, *after, *same_start])
                new = _new_candidate_findings(baseline, trial)
            if new and (any(f.get('shift_id') != shift['id'] and f.get('person_id') != pid
                            and not _quota_finding(f) for f in new)
                        or (index.get('cross_session_covered_rules') and own)):
                base_extra = {
                    'focus_ids': [shift['id'], *before, *after], 'person_rule_subjects': {pid},
                    'skip_coverage': False, 'quota_subjects': (), '_person_dates_cache': index['dates'],
                    '_policy_applies_cache': policy_applies_cache, '_staffing_selection_source': fast,
                    '_supervision_commitments': fast['_supervision_commitments'],
                    '_reuse_supervision_commitments': True, 'shifts': keep, '_staffing_baseline': 'candidate_baseline',
                }
                base_view = trial_snap.view(**base_extra) if type(trial_snap) is EvaluationSnapshot else {**trial_snap, **base_extra}
                unchanged_check = with_person_baseline(
                    evaluate(base_view, explain_findings=False, session_cache=_session_cache_for(index, trial_pols),
                             trial_cache=trial_cache, include_fairness_goals=False, session_focus={shift['id']}),
                    pid, mine, finding_observations(base_quota))
                left = {(_candidate_finding_key(f), f['severity']) for f in _new_candidate_findings(unchanged_check, trial)}
                new = [f for f in new if (_candidate_finding_key(f), f['severity']) in left]
            if split_out and split_out[1]:
                seen = {(_candidate_finding_key(f), f['severity']) for f in new}
                new.extend(f for f in split_out[1] if (_candidate_finding_key(f), f['severity']) not in seen)
            if replaced and (removed := outgoing_changes()):
                seen = {(_candidate_finding_key(f), f['severity']) for f in new}
                new.extend(f for f in removed if (_candidate_finding_key(f), f['severity']) not in seen)
            bal = (inc_balance(candidate_participants, seats_is_kept=(seats is kept and not holds))
                   if inc_balance is not None else ())
            if new or bal:
                # Match the two-pass order: Pass 1 (person/quota/outgoing/balance) before Pass 2 (session cover).
                from packages.domain.generation import COVERAGE_CODES
                pass1, pass2 = [], []
                for f in new:
                    if (f.get('shift_id') == shift['id']
                            and (f.get('person_id') is None or f.get('code') in COVERAGE_CODES)
                            and not _quota_finding(f) and not _standalone_balance_finding(f)):
                        pass2.append(f)
                    else:
                        pass1.append(f)
                new = [*pass1, *bal, *pass2]
            new = _with_unresolved_quotas(new, trial, base_quota)
            status = candidate_status(new)
            fills = status != 'blocked' and not any(r.get('places_open', 0) > 0 for r in trial['coverage'])
            if resolution_keys is not None:
                info['resolves'] = _resolves_target(trial, resolution_keys)
            report_out = (_single_shift_quota_report(pid, target, candidate)
                          if (skip_pid_quota and include_reason_short and not new) else trial.get('quota_report'))
            if split_out and split_out[2] and report_out:
                report_out = {**report_out, 'rows': [*report_out.get('rows', ()), *split_out[2].get('rows', ())]}
            elif split_out and split_out[2] and not report_out:
                report_out = split_out[2]
            return explained({**info, 'status': status, 'fills': fills,
                              'findings': [reason(f) for f in new]}, report_out)
        reduced = {**index['fast'], **eval_quota_scope, 'focus_ids': [shift['id'], *before, *after], 'person_rule_subjects': {pid},
                   '_allow_session_cache_with_skip_coverage': True, 'skip_coverage': True,
                   '_person_dates_cache': index['dates'],
                   '_fair_share_eligibility_policies': index['fast']['policies'],
                   **{name: [row for person in sorted(people) for row in rows_of[name].get(person, ())]
                      for name in PERSON_ROWS if name in source}}
        if index['personal'] is not None:  # their own rules only (see people_index); the check with cover reads them all
            reduced['policies'] = [rule for rule, named in index['personal'] if named is None or pid in named
                                   or rule['definition']['rule']['kind'] == 'block_quota' and outgoing & named]
        pol_key = tuple(id(policy) for policy in reduced['policies'])
        policy_views = index.setdefault('replacement_policy_views', {})
        if pol_key not in policy_views:
            policy_views[pol_key] = (counting_views(index['fast'], reduced['policies']),
                                     policy_group_tiers(reduced['policies']))
        counted_pols, group_tiers = policy_views[pol_key]
        reduced.update(_active_policies=reduced['policies'], _counted_policies=counted_pols,
                       _person_rows=index_person_rows(reduced), _policy_group_tiers=group_tiers,
                       _workload_normalization_cache={}, _distribution_cache={}, _allocation_match_cache={}, _policy_applies_cache=policy_applies_cache,
                       _participation_cache={}, _series_candidate_cache={}, _categories_cache={}, _capabilities_cache={},
                       _staffing_selection_source=index['fast'])
        base_trial = {**reduced, 'shifts': keep}
        base_trial.update(_supervision_commitments=supervision_commitments(base_trial),
                          _reuse_supervision_commitments=True)
        candidate_commitments = _trial_supervision_commitments(base_trial, shift, candidate_participants)
        trial_data = {**reduced, '_supervision_commitments': candidate_commitments,
                      '_reuse_supervision_commitments': True,
                      'shifts': [target if row['id'] == shift['id'] else row for row in keep]}
        base_quota = (quota_findings(eval_quota_subjects)
                      if (not skip_pid_quota or (index['balance_goals'] and inc_balance is None))
                      else {'findings': [], '_plain_findings': True})
        baseline = with_person_baseline(safety_baseline(), pid, mine, finding_observations(base_quota))

        def unchanged(view, marker, quota=()):
            """The same check on the same sessions without the candidate; with_person_baseline drops goal rows."""
            return with_person_baseline(evaluate({**view, '_staffing_baseline': marker}, explain_findings=False,
                                                 session_cache=_session_cache_for(index, view['policies']),
                                                 trial_cache=trial_cache, include_fairness_goals=False), pid, mine, quota)
        goal_source = None
        if index['balance_goals'] and inc_balance is None:
            # A placement changes attendance in the same complete goal window and eligible population.
            dist_cache = index['fast'].setdefault('_distribution_cache', {})
            fse_cache = index['fast'].setdefault('_fair_share_eligibility', {})
            goal_source = {**index['fast'], 'person_rule_subjects': subjects,
                           '_distribution_cache': dist_cache, '_fair_share_eligibility': fse_cache,
                           'shifts': [target if row['id'] == shift['id'] else row for row in index['fast']['shifts']],
                           '_supervision_commitments': _trial_supervision_commitments(index['fast'], shift, candidate_participants)}
        trial = evaluate(trial_data, quota_source=quota_source, goal_source=goal_source,
                         explain_findings=False, session_cache=_session_cache_for(index, reduced['policies']),
                         trial_cache=trial_cache, include_fairness_goals=want_trial_goals)
        # Quotas and goals keep their own shared baseline (base_quota).
        new = _placement_findings(baseline, trial, lambda: unchanged(
            {**base_trial, 'quota_subjects': ()}, 'candidate_baseline', finding_observations(base_quota)))
        if split_out and split_out[1]:
            seen = {(_candidate_finding_key(f), f['severity']) for f in new}
            new.extend(f for f in split_out[1] if (_candidate_finding_key(f), f['severity']) not in seen)
        if replaced and (removed := outgoing_changes()):
            seen = {(_candidate_finding_key(f), f['severity']) for f in new}
            new.extend(f for f in removed if (_candidate_finding_key(f), f['severity']) not in seen)
        if inc_balance is not None:
            new.extend(inc_balance(candidate_participants, seats_is_kept=(seats is kept and not holds)))
        if not strict_session_safety:
            new = [finding for finding in new if finding.get('person_id') is not None]
        new = _with_unresolved_quotas(new, trial, base_quota)
        status = candidate_status(new)
        fills = False
        supervision = definition.get('supervision') or {}
        trainee = bool(supervision) and is_trainee(index['fast'], supervision,
                                               {'person_id': pid, 'participation': 'staff', '_shift': mine},
                                               start, end, mine)
        # Recheck session/global safety with coverage enabled: whoever can't take the duty also reads what stops everybody
        # (a full session). The best mode names no reasons, so it skips this expensive path for them.
        if (trainee or not best and strict_session_safety
                or status != 'blocked' and (not best or status == 'ok' or cover)):
            covered_baseline = with_person_baseline(safety_baseline(), pid, mine)
            if policy_scope is not None:
                extra_s = [row for row in keep if row['id'] != shift['id']]
                cov_pols, cov_counted, cov_tiers, cov_ranked = policy_scope.bundle(
                    partial=False, extra_shifts=extra_s, include_quotas=False, include_goals=False)
                full = {'policies': cov_pols, '_active_policies': cov_pols,
                        '_counted_policies': cov_counted, 'skip_coverage': False,
                        '_skip_staffing_quota': True, 'focus_ids': [shift['id']],
                        '_policy_group_tiers': cov_tiers, '_has_ranked_turns': (cov_pols, cov_ranked)}
            else:
                full = {'policies': index['fast']['policies'], '_active_policies': index['fast']['policies'],
                        '_counted_policies': index['fast']['_counted_policies'], 'skip_coverage': False,
                        '_skip_staffing_quota': True,
                        'focus_ids': [shift['id']], '_policy_group_tiers': index['fast']['_policy_group_tiers']}
            covered = evaluate({**trial_data, **full},
                               explain_findings=False, session_cache=_session_cache_for(index, full['policies']),
                               trial_cache=trial_cache, include_fairness_goals=False)
            if strict_session_safety:
                raw_covered_new = _new_candidate_findings(covered_baseline, covered)
                if raw_covered_new and (index.get('cross_session_covered_rules')
                                        or any(f.get('shift_id') != shift['id'] for f in raw_covered_new)):
                    left = {(_candidate_finding_key(f), f['severity'])
                            for f in _new_candidate_findings(unchanged({**base_trial, **full}, 'candidate_covered_baseline'), covered)}
                    covered_new = [f for f in raw_covered_new if (_candidate_finding_key(f), f['severity']) in left]
                else:
                    covered_new = raw_covered_new
            else:
                covered_new = []
            seen = {(_candidate_finding_key(f), f.get('severity')) for f in new}
            for covered_finding in covered_new:
                key = (_candidate_finding_key(covered_finding), covered_finding.get('severity'))
                if key not in seen:
                    new.append(covered_finding)
                    seen.add(key)
            status = candidate_status(new)
            # A role-only gap is not an open seat; a candidate who is blocked never "fills" (as in the other fill path).
            fills = status != 'blocked' and not any(r.get('places_open', 0) > 0 for r in covered['coverage'])
            if resolution_keys is not None:
                # Compare every line/bucket over the session: a deficit moving to another subinterval still remains.
                info['resolves'] = _resolves_target(covered, resolution_keys)
        report_out = (_single_shift_quota_report(pid, target, candidate)
                      if (skip_pid_quota and include_reason_short and not new) else trial.get('quota_report'))
        if split_out and split_out[2] and report_out:
            report_out = {**report_out, 'rows': [*report_out.get('rows', ()), *split_out[2].get('rows', ())]}
        elif split_out and split_out[2] and not report_out:
            report_out = split_out[2]
        return explained({**info, 'status': status, 'fills': fills,
                          'findings': [reason(f) for f in new]}, report_out)

    def load(pid):
        """(their duties in time order, hours this week, hours in the rota), kept per person and week until they move."""
        mine, known = duties.get(pid, []), index['loads'].setdefault(pid, {})
        if week_lo not in known:
            known[week_lo] = (sum((min(b, week_hi) - max(a, week_lo)).total_seconds() for _, _, a, b in mine if a < week_hi and week_lo < b) / 3600,
                              sum((b - a).total_seconds() for _, _, a, b in mine) / 3600)
        return mine, *known[week_lo]

    if best:
        # When removing the replaced person alone triggers an unavoidable mandatory finding on them,
        # no replacement candidate can achieve a non-blocked status.
        outgoing_has_warning = False
        if replaced and not index.get('has_companion_person_rules', True):
            removed_out = outgoing_changes()
            if any(f['severity'] == 'error' for f in removed_out):
                return [], slot
            outgoing_has_warning = any(f['severity'] == 'warning' for f in removed_out)
            split_out = outgoing_quota_delta()
            if split_out and any(f['severity'] == 'error' for f in split_out[1]):
                return [], slot
            if split_out and any(f['severity'] == 'warning' for f in split_out[1]):
                outgoing_has_warning = True
        combined_cover = (
            strict_session_safety
            and narrow_near
            and (not index['balance_goals'] or _can_use_incremental_balance())
            and (policy_scope is None or not policy_scope.shift_has_sup_continuity)
        )
        loads = {pid: load(pid) for pid in named}
        fallback = []
        ordered = sorted(named, key=lambda pid: best_order_key(loads[pid][1], loads[pid][2], pid, shift['id']))

        def _finish_best(pid, row):
            cand = {**seat_of(pid),
                    'supervisor_person_id': replaced.get('supervisor_person_id') if retain_assignment and replaced else None,
                    'team_lead': bool(holds and holds['team_lead'] or retain_assignment and replaced and replaced.get('team_lead')),
                    'id': 'candidate-' + pid + ('-in-place' if holds else ''), 'shift_id': shift['id']}
            row['can_lead'] = not _lead_failures_for(cand)
            return [row], slot

        def _unavoidable_target_warning(row):
            """A single-session COVERAGE_TARGET warning where even full attendance (len(kept) + 1) is below target
            cannot be cleared by any single-seat replacement; no later candidate can achieve 'ok'."""
            if (not combined_cover and row.get('supervision') is None) or index.get('cross_session_covered_rules'):
                return False
            max_headcount = len(kept) + 1
            return any(
                f.get('code') == 'COVERAGE_TARGET' and f.get('severity') == 'warning'
                and isinstance((det := f.get('detail') or {}).get('target'), int)
                and det.get('available') == max_headcount
                and det['target'] > max_headcount
                for f in row.get('findings', ())
            )

        for pid in ordered:
            if cheap_exclusion(pid, loads[pid][0]) is not None:
                continue
            row = check(pid, *loads[pid])
            if row.get('supervision') is not None and row['supervision']['proposal'] is None:
                continue
            if row['status'] == 'ok':
                return _finish_best(pid, row)
            if row['status'] == 'warn':
                if not fallback and (outgoing_has_warning or _unavoidable_target_warning(row)):
                    if not (combined_cover and row.get('supervision') is None):
                        row = check(pid, *loads[pid], cover=True)
                        if row.get('supervision') is not None and row['supervision']['proposal'] is None:
                            continue
                        if row['status'] == 'blocked':
                            continue
                    return _finish_best(pid, row)
                fallback.append((pid, row))
        for pid, row in fallback:
            if not (combined_cover and row.get('supervision') is None):
                row = check(pid, *loads[pid], cover=True)
            if row.get('supervision') is not None and row['supervision']['proposal'] is None:
                continue
            if row['status'] != 'blocked':
                return _finish_best(pid, row)
        return [], slot
    # Known refusals can stop a trial. A reason-overridable finding still needs the remaining safety checks.
    from packages.domain.solver_control import Cancelled
    rows = []
    has_choice = False
    queue, known = named, {}
    if progress:
        # Streaming checks likely choices first: no early blocker, no supervision plan, then best fit. Each row is
        # the same complete check in any order; the result keeps name order.
        from packages.domain.validation import trainee_intervals
        for pid in named:
            mine, week, hours = load(pid)
            known[pid] = mine, week, hours, cheap_exclusion(pid, mine)
        planned = {pid for pid in named if definition.get('supervision')
                   and trainee_intervals(index['fast'], shift, {**slot, 'person_id': pid})}
        queue = sorted(named, key=lambda pid: (known[pid][3] is not None, pid in planned,
                                               *best_order_key(known[pid][1], known[pid][2], pid, shift['id'])))
    for pid in queue:
        if cancelled and cancelled():
            raise Cancelled()
        if progress:
            mine, week, hours, exclusion = known[pid]
        else:
            mine, week, hours = load(pid)
            exclusion = cheap_exclusion(pid, mine)
        # Keep an explicit supervision plan visible even when the trainee has
        # an independent live absence/restriction; the final trial still blocks
        # the placement on that factual finding.
        if exclusion and exclusion['code'] in {'UNAVAILABLE', 'RESTRICTION', 'EXTERNAL_ROTATION'} and definition.get('supervision'):
            exclusion = None
        row = check(pid, mine, week, hours, exclusion=exclusion) if exclusion else check(pid, mine, week, hours)
        rows.append(row)
        if progress:
            first_choice = not has_choice and row['status'] != 'blocked'
            has_choice |= first_choice
            if first_choice or len(rows) % 20 == 0:
                progress(rows, len(named))
    if progress:
        position = {pid: i for i, pid in enumerate(named)}
        rows = sorted(rows, key=lambda row: position[row['person_id']])
    return rows, slot


WHY_SCORED = 12  # selected/session-mode row effects per request
WHY_SCORE_WORK = 2_000_000  # estimated snapshot work across full validator/scorer trials
# Retained-memory budget weighted by shifts, participants, people, and supporting rows (<= 64 MiB source + 8 MiB result).
WHY_SOURCE_CACHE_LIMIT = 4
WHY_SOURCE_CACHE_MAX_BYTES = 64 * 1024 * 1024
WHY_CACHE_LIMIT = 8
WHY_CACHE_MAX_BYTES = 8 * 1024 * 1024
_WHY_SOURCE_CACHE: OrderedDict = OrderedDict()
_WHY_RESULT_CACHE: OrderedDict = OrderedDict()
_WHY_CACHE_LOCK = Lock()


def why_runner_up(source, shift, selected, checked, validation, options, selected_score):
    """Rank only this session's eligible alternatives, with one exact trial per alternative."""
    from packages.domain.generation import COVERAGE_CODES, citation_finding_key
    from packages.domain.score import schedule_score
    from packages.domain.time import aware
    from packages.domain.validation import supervision_commitments
    existing, quota_errors = set(), []
    for finding in finding_observations(validation):
        if finding['severity'] != 'error':
            continue
        if _quota_finding(finding):
            quota_errors.append(finding)
        else:
            existing.add(citation_finding_key(finding))
    quota_before = {'_plain_findings': True, 'findings': quota_errors}
    upper = ('required', 'scheduled', 'trainees', 'maximum')
    lower = ('available', 'qualified_supervisors')

    def cover_key(f):
        detail = f.get('detail') or {}
        # Preserve every constraint identity (including capability and service), excluding only changing counts.
        identity = {k: v for k, v in detail.items()
                    if k not in ('scheduled', 'trainees', *lower, 'derived_findings', 'available_person_ids')}
        return tuple(f.get(k) for k in ('code', 'person_id', 'shift_id', 'rule_id')) + (json.dumps(identity, sort_keys=True),)

    cover = {}
    for f in finding_observations(validation):
        if f['severity'] == 'error' and f['code'] in COVERAGE_CODES:
            cover.setdefault(cover_key(f), []).append((aware(f['start']), aware(f['end']), f.get('detail') or {}))
    for intervals in cover.values():
        intervals.sort(key=lambda interval: (interval[0], interval[1]))

    def new_error(f):
        if f['severity'] != 'error' or _quota_finding(f) or citation_finding_key(f) in existing:
            return False
        if f['code'] not in COVERAGE_CODES:
            return True
        new, cursor, end = f.get('detail') or {}, aware(f['start']), aware(f['end'])
        # Removing an unavailable person can merge coverage intervals. Compare the complete new span.
        for lo, hi, old in cover.get(cover_key(f), []):
            if hi <= cursor:
                continue
            if lo > cursor:
                break
            if any(new.get(k, 0) > old.get(k, 0) for k in upper) or any(new.get(k, 0) < old.get(k, 0) for k in lower):
                return True
            cursor = max(cursor, hi)
            if cursor >= end:
                return False
        return True

    source = {**source, '_participation_cache': {}, '_assignment_presence_cache': {}}
    best, session_cache, trial_cache = None, {}, {}
    for row in checked:
        if row['person_id'] == selected_score['person_id'] or row['status'] == 'blocked':
            continue
        seat = {**(selected or {'start': shift['start'], 'end': shift['end'], 'participation': 'staff', 'overtime': False}),
                **((row.get('supervision') or {}).get('proposal') or {}),
                'id': 'why-' + row['person_id'], 'shift_id': shift['id'], 'person_id': row['person_id'], 'fixed': False}
        people = [p for p in shift['participants'] if selected is None or p['id'] != selected['id']] + [seat]
        trial = {**source, 'shifts': [dict(s, participants=people) if s['id'] == shift['id'] else s for s in source['shifts']]}
        trial['_supervision_commitments'] = supervision_commitments(trial)
        result = evaluate(trial, session_cache=session_cache, trial_cache=trial_cache, explain_findings=False)
        if not _quotas_complete(result):
            return None, False
        if any(new_error(f) for f in finding_observations(result)):
            continue
        quota_after = {'_plain_findings': True, 'findings': [f for f in finding_observations(result)
                       if f['severity'] == 'error' and _quota_finding(f)]}
        changes = _new_candidate_findings(quota_before, quota_after) if quota_after['findings'] else []
        if changes:
            continue
        score = schedule_score(trial, result, options, limit=0)
        rank = (-score['score'], -score['uncapped_score'], row['person_id'])
        if best is None or rank < best[0]:
            best = (rank, row, score)
    if best is None:
        return None, True
    _, row, score = best
    return {'person_id': row['person_id'], 'display_name': row['display_name'],
            'point_difference': round(selected_score['score'] - score['score'], 1),
            'uncapped_point_difference': round(selected_score['uncapped_score'] - score['uncapped_score'], 1)}, True


def prepare_why(db, actor, value: s.WhyInput):
    """Read the explanation's inputs so the caller can close the transaction before pure work."""
    from .events import projection_expiry
    require_role(actor, *PLANNER_ROLES)
    # Never read or write process-local caches inside a write transaction (rolled-back flushes reuse revisions).
    can_cache_why = hasattr(db, 'get_bind') and not _in_write_transaction(db)
    workspace = scoped(db, m.Workspace, value.workspace_id, actor,
                       options=(defer(m.Workspace.validation),) if can_cache_why else ())
    expected(workspace, value.expected_revision)
    val_is_none = None
    val_evaluated_at = None
    val_stamp = None
    if can_cache_why:
        meta_row = db.execute(
            select(
                m.Department,
                m.Organisation,
                m.Workspace.validation.is_(None),
                m.Workspace.validation['evaluated_at'].as_string(),
                m.Workspace.validation['fingerprint'].as_string(),
                m.Workspace.validation['error_count'].as_string(),
                m.Workspace.validation['warning_count'].as_string(),
                m.Workspace.validation['diagnostic_version'].as_string(),
                m.Workspace.validation['engine_version'].as_string(),
                m.Workspace.validation['_rounds_pending'].as_string(),
                m.Workspace.validation['_ranked_pending'].as_string(),
                m.Workspace.validation['scope'].as_string(),
                # A cleared check can be SQL NULL or JSON null. No other value means absent.
                func.length(func.nullif(cast(m.Workspace.validation, String), 'null')),
                select(m.Job.id).where(
                    m.Job.department_id == actor.department_id, m.Job.workspace_id == workspace.id,
                    m.Job.kind == 'validation', m.Job.status.in_(('queued', 'running'))).exists(),
            )
            .join(m.Organisation, m.Organisation.id == m.Department.organisation_id)
            .join(m.Workspace, m.Workspace.department_id == m.Department.id)
            .where(m.Workspace.id == workspace.id)
        ).one()
        department, organisation = meta_row[0], meta_row[1]
        val_is_none = bool(meta_row[2])
        val_evaluated_at = None if val_is_none else meta_row[3]
        val_stamp = None if val_is_none else tuple(meta_row[3:-1])
        unchecked = meta_row[-2] is None and meta_row[-1] is False
    else:
        department = db.get(m.Department, workspace.department_id)
        organisation = db.get(m.Organisation, department.organisation_id)
    # Recurring blocking events project from today's local date, and each leaves the inputs at its own end: key both.
    engine_ref, pool_ref = _engine_refs(db) if can_cache_why else (None, None)
    source_key = None
    event_hint = None
    event_expiry = None
    if can_cache_why:
        from apps.api.settings import quota_policy_limit
        event_hint = hint_with_event_local_date(db, workspace, context_draft_hint(db, workspace), organisation)
        if not currency_match(event_hint, event_hint):
            can_cache_why = False
        else:
            event_expiry = projection_expiry(db, organisation.id)
            source_key = (engine_ref, actor.organisation_id, actor.department_id, workspace.id, workspace.revision,
                          workspace.content_revision, organisation.revision, organisation.input_revision,
                          organisation.availability_revision, department.revision, department.catalogue_revision,
                          quota_policy_limit(),
                          snapshot_hash(event_hint),
                          event_expiry,
                          pool_ref)
    source = None
    cached_entry = None
    if can_cache_why:
        with _WHY_CACHE_LOCK:
            cached = _lru_get(_WHY_SOURCE_CACHE, source_key)
        if cached is not None:
            if _cached_events_current(
                    db, workspace,
                    cached_at=cached['cached_at'],
                    event_window=cached['event_window'],
                    has_recurring_events=cached['has_recurring_events']):
                cached_entry = cached
                source = _shallow_snapshot_copy(cached['source'])
                if cached.get('base_index') is not None:
                    # The base index is immutable after construction. ``why``
                    # checks out fresh request caches before running trials.
                    source['_why_base_index'] = cached['base_index']
            else:
                with _WHY_CACHE_LOCK:
                    if _WHY_SOURCE_CACHE.get(source_key) is cached:
                        _WHY_SOURCE_CACHE.pop(source_key)
    if source is None:
        cached_at = m.now() if can_cache_why else None
        source = domain_snapshot(db, workspace)
        if can_cache_why:
            stored = _shallow_snapshot_copy(source)
            # `projection_expiry` already queried all active recurring blockers across the organisation:
            # reuse its result here instead of running an extra SELECT on cold miss.
            has_recurring_events = bool(
                event_expiry is not None or (event_hint or {}).get('event_local_date') is not None
            )
            why_entry = {
                'source': stored,
                # Filled lazily by ``why`` after the first request. Building an
                # index here would move pure CPU work into the database phase.
                'base_index': None,
                'validation_cache': {},
                'base_score_cache': {},
                'cached_at': cached_at,
                'event_window': _snapshot_event_window(workspace, source) if has_recurring_events else None,
                'has_recurring_events': has_recurring_events,
                'weight_bytes': _estimate_snapshot_bytes(stored, with_index=True),
            }
            with _WHY_CACHE_LOCK:
                for old_key in [k for k in _WHY_SOURCE_CACHE if k[0]() is None or k[-1]() is None]:
                    _WHY_SOURCE_CACHE.pop(old_key, None)
                _lru_set(_WHY_SOURCE_CACHE, source_key, why_entry, WHY_SOURCE_CACHE_LIMIT,
                         max_weight=WHY_SOURCE_CACHE_MAX_BYTES,
                         weight_fn=lambda e: e['weight_bytes'])
            cached_entry = why_entry
    require(len(source['focus_ids']) <= MAX_SCOPE_SHIFTS * 2, 'STAFFING_SCOPE_LIMIT', 'Narrow the planning period to see why.', 409)
    # Keep the evidence out of the public result, but let the pure Why phase
    # reuse it instead of evaluating the complete rota again.
    defaults = source['department'].get('generation_defaults')
    if can_cache_why and cached_entry is not None and val_is_none is not None:
        if val_is_none:
            validated = None
        else:
            val_cache_key = (val_stamp, source.get('fingerprint'), snapshot_hash(defaults))
            with _WHY_CACHE_LOCK:
                v_cache = cached_entry.setdefault('validation_cache', {})
                has_hit = val_cache_key in v_cache
                validated = v_cache.get(val_cache_key) if has_hit else None
            if not has_hit:
                validated = _current_validation(workspace, source, defaults)
                with _WHY_CACHE_LOCK:
                    v_cache = cached_entry.setdefault('validation_cache', {})
                    if len(v_cache) >= 2:
                        v_cache.clear()
                    v_cache[val_cache_key] = validated
        source['_why_validation'] = validated
        source['_why_validation_immutable'] = True
        source['_why_validation_stamp'] = val_stamp
    else:
        source['_why_validation'] = _current_validation(workspace, source, defaults)
        source['_why_validation_immutable'] = True
    if workspace.status in ('published', 'superseded'):
        from .people import issued_roles
        source['_why_issued_roles'] = {ident: role for roles in issued_roles(db, db.scalars(select(m.Publication.id).where(
            m.Publication.workspace_id == workspace.id)).all()).values() for ident, role in roles.items()}
    # The answer shows names and the rota's revision, which the input fingerprint leaves out: key it like its source.
    # A check can be stored without a new revision; the answer is made from it.
    if can_cache_why and source_key is not None:
        source['_why_key'] = source_key, val_evaluated_at
        source['_why_entry'] = cached_entry
        # Never promote a rejected stored check, a pending job, or clock-dependent projections.
        eligible = (unchecked and workspace.status == 'draft' and not workspace.base_publication_id
                    and not cached_entry['has_recurring_events'])
        # A check can arrive without a workspace revision. Retire even in-flight producers
        # when the observed stamp changes, including a return to the same absent state.
        generation = (val_stamp, source['fingerprint']) if eligible else None
        with _WHY_CACHE_LOCK:
            if cached_entry.get('unchecked') != generation:
                cached_entry['unchecked'] = generation
                if old := cached_entry.pop('fallback', None):
                    cached_entry['weight_bytes'] -= _fallback_bytes(old)
            source['_why_unchecked'] = cached_entry.get('unchecked')
    return source, defaults


def _fallback_bytes(saved):
    return getsizeof(saved) + getsizeof(saved[0]) + getsizeof(saved[1])


def _why_fallback(source, options, entry, key, generation, option_hash):
    """Retain one immutable check and score. Each reader gets its own mutable values."""
    from packages.domain.score import schedule_score

    fingerprint = source.get('fingerprint')

    def current():
        return (_WHY_SOURCE_CACHE.get(key) is entry and entry.get('unchecked') is generation
                and key[0]() is not None and key[-1]() is not None
                and fingerprint and entry['source'].get('fingerprint') == generation[1] == fingerprint)

    if generation is not None:
        with _WHY_CACHE_LOCK:
            if not current():
                generation = None
            saved = entry.get('fallback') if generation is not None else None
        if saved is not None and saved[0] == option_hash:
            return json.loads(saved[1])
        if saved is not None:
            generation = None  # A different option set cannot replace the entry's one pair.

    check = evaluate(source, explain_findings=False, session_parts=True)
    score = schedule_score(source, check, options, limit=0)
    quota = check.get('quota_report')
    if (generation is None or check.get('fingerprint') != fingerprint or _reusable_parts(check) is None
            or check.get('scope') is not None or check.get('display_pending') or check.get('checking')
            or check.get('_rounds_pending', False) is not False or check.get('_ranked_pending', False) is not False
            or ('quota_report' in check and (not isinstance(quota, dict) or quota.get('complete') is not True))
            or {row['shift_id'] for row in check.get('coverage', ())} != set(source['focus_ids'])):
        return check, score
    pair = [check, score]
    try:
        packed = json.dumps(pair, separators=(',', ':'), allow_nan=False).encode()
    except (TypeError, ValueError):
        return check, score  # Non-JSON evidence is usable only in this request.
    saved = (option_hash, packed)
    weight = _fallback_bytes(saved)
    if weight + entry['weight_bytes'] <= WHY_SOURCE_CACHE_MAX_BYTES and json.loads(packed) == pair:
        with _WHY_CACHE_LOCK:
            if current() and 'fallback' not in entry:
                entry['fallback'] = saved
                entry['weight_bytes'] += weight
                _lru_set(_WHY_SOURCE_CACHE, key, entry, WHY_SOURCE_CACHE_LIMIT,
                         max_weight=WHY_SOURCE_CACHE_MAX_BYTES, weight_fn=lambda e: e['weight_bytes'])
    return check, score


def why(source, options, value: s.WhyInput) -> dict:
    """The planner's Why tab: for one session everyone in the department, or for one person each of the given sessions,
    sorted into assigned / free / blocked by a rule / unavailable / not eligible with the reasons fill options gives
    (the shared validator; an absence never says why) and, for the first few assigned or free, the score effect.
    Read-only, for anyone who may read the rota's rules; nothing is saved."""
    option_payload = options.model_dump(mode='json') if hasattr(options, 'model_dump') else options
    option_hash = snapshot_hash(option_payload)
    # A source without a key (not from prepare_why, or from a write transaction) has no known revisions,
    # so its answer is never kept. Keep engine_ref/[1..4]/pool_ref at the outer positions for tenant & engine pruning
    # while embedding the complete prepare_why source key (names, revisions, expiry, DB) and stored check timestamp.
    why_key = source.get('_why_key')
    cache_key = None
    if why_key is not None:
        src_key, validated_at = why_key
        engine_ref, org_id, dept_id, ws_id, ws_rev, *_, pool_ref = src_key
        cache_key = (engine_ref, org_id, dept_id, ws_id, ws_rev, src_key, validated_at, source.get('fingerprint'),
                     tuple(value.shift_ids), value.person_id, value.runner_up,
                     option_hash, WHY_SCORED, WHY_SCORE_WORK, pool_ref)
    if cache_key is not None:
        with _WHY_CACHE_LOCK:
            cached_result = _lru_get(_WHY_RESULT_CACHE, cache_key)
            if cached_result is not None:
                return copy.deepcopy(cached_result)
    from packages.domain.score import placement_effects, schedule_score
    from packages.domain.solver_summary import WHY_GROUPS, why_group
    from packages.domain.supervision_teams import shown_role
    from packages.domain.validation import role_on_duty
    workspace, issued_roles = source['workspace'], source.get('_why_issued_roles') or {}
    focus = set(source['focus_ids'])
    by_id = {row['id']: row for row in source['shifts'] if row['id'] in focus}
    require(all(sid in by_id for sid in value.shift_ids), 'NOT_FOUND', 'Session not found in this rota', 404)
    department_people = {row['person_id'] for row in source['memberships'] if row['department_id'] == workspace['department_id']}
    require(value.person_id is None or value.person_id in department_people, 'NOT_FOUND', 'Person not found in this department', 404)
    require(len(department_people) <= MAX_DIRECTORY_MATCHES, 'STAFFING_DIRECTORY_LIMIT', 'Narrow the department to see why.', 409)
    raw_validation = source.get('_why_validation')
    validation = (raw_validation if source.get('_why_validation_immutable')
                  else copy.deepcopy(raw_validation) if raw_validation else None)
    val_stamp = source.get('_why_validation_stamp')
    entry = source.get('_why_entry')
    generation = source.get('_why_unchecked')
    if (why_key is None or why_key[1] is not None or entry is None or value.runner_up or raw_validation is not None
            or '_why_validation_stamp' not in source or generation != (val_stamp, source.get('fingerprint'))
            or '_partial' in source or source.get('operational')):
        generation = None
    if validation and {row['shift_id'] for row in validation.get('coverage', ())} != focus:
        validation = None
    if value.runner_up and value.person_id:
        # Runner-up safety compares alternatives with the exact current source; a stored check can be stale when
        # an input snapshot was refreshed without a matching publication check.
        # shortcut: bypass cached validation for runner-up scoring until the snapshot writer and check writer share
        # one atomic input/check receipt; remove when that receipt is persisted.
        validation = None
    base_score, trial_cache = None, {}  # every session's trials change seats on this one rota
    wanted = {value.person_id} if value.person_id else department_people
    budget, work, sessions = WHY_SCORED, WHY_SCORE_WORK, []
    # Source snapshots are already revision/event validated in ``prepare_why``.
    # Reuse their expensive immutable people index when available, while
    # checking out fresh mutable caches so candidate trials cannot contaminate a
    # later request or the retained cache entry.
    cached_base_index = source.get('_why_base_index')
    if cached_base_index is None:
        index_source = {
            k: v for k, v in source.items()
            if k not in {'_why_validation', '_why_validation_immutable', '_why_validation_stamp',
                         '_why_issued_roles', '_why_key', '_why_base_index', '_why_entry', '_why_unchecked'}
        }
        base_index = people_index(index_source)
        _prewarm_immutable_base_index(base_index, department_people)
        if why_key is not None:
            source_key, _ = why_key
            with _WHY_CACHE_LOCK:
                cached_entry = _lru_get(_WHY_SOURCE_CACHE, source_key)
                if cached_entry is not None and cached_entry is entry and cached_entry.get('base_index') is None:
                    cached_entry['base_index'] = base_index
        cached_base_index = base_index
    index = _checkout_staffing_index(cached_base_index)
    source = index['fast']
    cost = (len(source['shifts']) + sum(len(s['participants']) for s in source['shifts'])
            + len(source['people']) * (len(index['fast']['policies']) + 1) + len(source.get('wishes') or []))
    for shift in sorted((by_id[sid] for sid in dict.fromkeys(value.shift_ids)), key=lambda row: (row['start'], row['id'])):
        if inactive(shift):
            sessions.append({'shift_id': shift['id'], 'cancelled': shift['cancelled'], 'closed': shift.get('closed', False), 'rows': [],
                             'score_status': 'not_applicable', 'runner_up': None})
            continue
        rows = [{'person_id': p['person_id'], 'display_name': source['people'][p['person_id']]['display_name'],
                 'group': 'assigned', 'assignment_id': p['id'], 'team_lead': bool(p.get('team_lead')),
                 # An issued rota is not read by today's ranks: it has the roles it was issued with.
                 'participation': shown_role({**p, 'role_on_duty': issued_roles.get(p['id'])})
                 if workspace['status'] in ('published', 'superseded') else role_on_duty(source, shift, p),
                 'supervisor_person_id': p.get('supervisor_person_id'), 'findings': []}
                for p in shift['participants'] if p['person_id'] in wanted and p['person_id'] in source['people']]
        checked, _ = check_people(source, shift, None, wanted, index=index)
        rows += [{**row, 'group': why_group(row)} for row in checked]
        rows.sort(key=lambda r: (WHY_GROUPS.index(r['group']),
                                *best_order_key(r.get('week_hours', 0), r.get('rota_hours', 0), r['person_id'], shift['id'])))
        scored = [r['person_id'] for r in rows if (value.person_id or r['group'] in {'assigned', 'free'})
                  and not (r.get('supervision') and r['supervision']['proposal'] is None)][:budget]
        runner_up, status = None, 'not_applicable'
        if scored:
            selected = next((p for p in shift['participants'] if p['person_id'] == value.person_id), None)
            trials = len(scored) + (base_score is None)
            if trials * cost > work:
                sessions.append({'shift_id': shift['id'], 'cancelled': False, 'rows': rows,
                                 'score_status': 'work_limit', 'runner_up': None})
                continue
            work -= trials * cost
            budget -= len(scored)
            if base_score is None:
                if validation is None:
                    validation, base_score = _why_fallback(
                        source, options, entry, why_key[0] if why_key else None, generation, option_hash)
                elif why_key is not None and val_stamp is not None:
                    bs_key = (val_stamp, option_hash)
                    cached_bs = None
                    with _WHY_CACHE_LOCK:
                        src_entry = _lru_get(_WHY_SOURCE_CACHE, why_key[0])
                        if src_entry is not None:
                            cached_bs = src_entry.setdefault('base_score_cache', {}).get(bs_key)
                    if cached_bs is not None:
                        base_score = copy.deepcopy(cached_bs)
                    else:
                        base_score = schedule_score(source, validation, options, limit=0)
                        with _WHY_CACHE_LOCK:
                            src_entry = _lru_get(_WHY_SOURCE_CACHE, why_key[0])
                            if src_entry is not None:
                                bs_cache = src_entry.setdefault('base_score_cache', {})
                                if len(bs_cache) >= 4:
                                    bs_cache.clear()
                                bs_cache[bs_key] = copy.deepcopy(base_score)
                else:
                    base_score = schedule_score(source, validation, options, limit=0)
            start, end = index['times'][shift['id']]
            # Recheck simultaneous cover/supervision peers; every person and department report stays complete.
            # Whoever comes or goes here may also be kept elsewhere at this time with a typed reason: that duty's peers too.
            moved = {**shift, 'participants': [*shift['participants'], *(
                {'person_id': pid, 'start': shift['start'], 'end': shift['end']} for pid in scored)]}
            spans = [(start, end), *(index['times'][peer['id']] for peer in reason_peers(source['shifts'], [moved])
                                     if peer['id'] in index['times'])]
            trial_source = {**source, '_partial': {
                'shifts': {sid for sid, (a, b) in index['times'].items()
                           if sid in focus and any(a < hi and lo < b for lo, hi in spans)},
                'people': set(source['people']), 'complete': True, 'previous': validation}}
            # With everyone's findings indexed, a score trial rechecks only the person it moves.
            own_seat = _reusable_parts(validation) is not None and not source.get('operational')
            effects = placement_effects(
                {**trial_source, '_partial': {**trial_source['_partial'], 'assignment_only': own_seat}},
                validation, shift['id'], scored, options, base_score=base_score, trial_cache=trial_cache,
                proposals={r['person_id']: r['supervision']['proposal'] for r in rows
                           if r.get('supervision') and r['supervision']['proposal'] is not None})
            for row in rows:
                if row['person_id'] in effects:
                    row['effect'] = effects[row['person_id']]
            status = 'complete'
            if value.runner_up and value.person_id:
                comparison_complete = _quotas_complete(validation)
                if comparison_complete:
                    alternatives, _ = check_people(source, shift, selected, department_people, index=index, retain_assignment=True)
                    alternatives = [r for r in alternatives if r['person_id'] != value.person_id]
                    comparison_complete = not any(_unresolved_quota_finding(f)
                                                  for row in alternatives for f in row['findings'])
                if comparison_complete:
                    alternatives = [r for r in alternatives if r['status'] != 'blocked']
                    # Reserve every eligible alternative, never certify the best of a truncated candidate set.
                    if len(alternatives) * cost > work:
                        status = 'work_limit'
                    else:
                        work -= len(alternatives) * cost
                        effect = effects[value.person_id]
                        runner_up, comparison_complete = why_runner_up(
                            trial_source, shift, selected, alternatives, validation, options,
                            {'person_id': value.person_id, 'score': effect['score_with'],
                             'uncapped_score': effect['uncapped_score_with']})
                if not comparison_complete:
                    # Keep the selected person's score effect while marking the comparison unavailable.
                    status = 'not_applicable'
        if any((value.person_id or r['group'] in {'assigned', 'free'}) and 'effect' not in r for r in rows):
            status = 'work_limit'
        sessions.append({'shift_id': shift['id'], 'cancelled': False, 'rows': rows,
                         'score_status': status, 'runner_up': runner_up})
    result = {'workspace_id': workspace['id'], 'workspace_revision': workspace['revision'], 'source_fingerprint': source['fingerprint'],
            'person_id': value.person_id, 'evaluated_at': m.now().isoformat(), 'sessions': sessions, 'scored_limit': WHY_SCORED,
            'basis': 'Every active rule is checked for each person on this session and their neighbouring duties. '
                     'Score effects compare the current rota with and without them across all five score components, '
                     'plus the separate publication gate. Saved rotas have no stability baseline. '
                     'Runner-up compares the best eligible alternative in the same place, by score then uncapped score '
                     'then person ID; a positive difference favours the selected person. Work-limited comparisons '
                     'have no runner-up. Incomplete quota checks also prevent a runner-up comparison. Nothing is saved.'}
    if cache_key is not None:
        with _WHY_CACHE_LOCK:
            for old_key in [k for k in _WHY_RESULT_CACHE if k[0]() is None or k[-1]() is None]:
                _WHY_RESULT_CACHE.pop(old_key, None)
            _lru_set(_WHY_RESULT_CACHE, cache_key, copy.deepcopy(result), WHY_CACHE_LIMIT,
                     max_weight=WHY_CACHE_MAX_BYTES,
                     weight_fn=_estimate_why_result_bytes)
    return result
