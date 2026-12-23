"""Bounded coordinator decision support; never authority, assignment or consent."""

import copy
from collections import OrderedDict, defaultdict
from hashlib import sha256
from threading import Lock
from weakref import ref
from packages.domain.recurrence import inactive
from packages.domain import leadership
import uuid
from sqlalchemy import func, select
from sqlalchemy.orm import defer
from apps.api import models as m
from apps.api.auth import require_role
from apps.api.errors import require
from apps.api.snapshots import (context_draft_hint, currency_match, domain_snapshot, fingerprints,
                                 hint_with_event_local_date, occurrences_unchanged_since, preparation_stamp,
                                 snapshot_hash)
from packages.contracts import schemas as s
from packages.domain.solver_summary import REASON_KIND  # reason tags shared with the auto-schedule summary
from packages.domain.assignment_override import assignment_override_allowed
from packages.domain.conditions import counting_key, counting_views, policy_rule_ids, reported_rule_id
from packages.domain.fix_list_facts import candidate_reason_short
from packages.domain.quotas import quota_deviation_direction
from packages.domain import validation as _validation_mod
from packages.domain.validation import evaluate, finding_observations, prepare_assignment_trials
from .common import scoped, expected
from .planner_tools import PLANNER_ROLES, assignment_stamp

_DEFAULT_EVALUATE = evaluate
_DEFAULT_SUPERVISION_COMMITMENTS = _validation_mod.supervision_commitments

MAX_SCOPE_SHIFTS = 1000
MAX_DIRECTORY_MATCHES = 10000
MAX_FINDINGS = 100
MAX_CANDIDATE_REASONS = 12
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

# Codes produced exclusively during the coverage pass of `validation.evaluate` (skip_coverage=False).
_COVERAGE_PASS_ONLY_CODES = frozenset({
    'COVERAGE_GAP', 'COVERAGE_TARGET', 'OPEN_EXTRA_COVER', 'SURPLUS_COVER',
    'CAPABILITY_GAP', 'DISTINCT_PERSON_GAP', 'MAXIMUM_PARTICIPANTS',
    'SCOPED_COVERAGE_GAP', 'SCOPED_PARTICIPANT_LIMIT', 'CAPACITY_OVERFLOW', 'STAFFING_COMBINATION_TARGET',
    'SUPERVISION_GAP', 'SUPERVISION_PAIRING', 'ATTACHMENT_PAIRING', 'SUPERVISOR_CAPACITY',
    'SUPERVISION_RANK', 'SUPERVISOR_SCOPED_CAPACITY', 'SUPERVISION_LEVEL', 'SUPERVISION_UNCONFIGURED',
    'LEAD_GAP', 'HANDOVER_OVERLAP', 'HANDOVER_AMBIGUOUS',
})


def _is_coverage_pass_finding(finding):
    """True for findings emitted only during the coverage pass (skip_coverage=False)."""
    code = finding.get('code')
    return (code in _COVERAGE_PASS_ONLY_CODES
            or (code == 'LEAD_NOT_QUALIFIED' and 'winning_tier' in (finding.get('detail') or {})))


# Explicit allow-list of rule kinds proven safe for the single-pass `_partial` candidate fast path
# and duty-window slicing. Any rule kind not listed here (including any future rule kind) automatically
# falls back to the full canonical validator path.
_PARTIAL_SAFE_RULE_KINDS = frozenset({
    'restriction',
    'min_rest',
    'travel_buffer',
    'forbidden_transition',
    'max_hours',
    'max_duties',
    'max_consecutive_days',
    'max_consecutive_weekends',
    'minimum_cover',
    'maximum_participants',
    'supervision_limit',
    'team_lead_requirement',
    'staffing_combinations',
    'spread_evenly',
    'block_quota',
    'allocation_overtime',
    'allocation_preference',
    'absence_closure',
    'balance_goal',
})


def _policy_partial_safe(policy):
    """True only when `policy` belongs to the explicit allow-list and uses single-shift-safe options."""
    defn = policy.get('definition') or {}
    rule = defn.get('rule') or {}
    kind = rule.get('kind')
    if kind == 'balance_goal':
        return (defn.get('severity', 'mandatory') == 'advisory'
                and rule.get('metric') == 'workload'
                and rule.get('aim') in {None, 'workload_spread'}
                and rule.get('distribution', 'people') == 'people')
    if rule.get('aim') is not None:
        return False
    if policy.get('status') != 'active':
        return True
    if kind not in _PARTIAL_SAFE_RULE_KINDS:
        return False
    if kind == 'minimum_cover':
        return (rule.get('aggregation', 'assignment') == 'assignment'
                and rule.get('selection_period', 'duty') == 'duty')
    if kind == 'maximum_participants':
        return rule.get('aggregation', 'assignment') == 'assignment'
    if kind == 'spread_evenly':
        return rule.get('within', 'session') == 'session'
    if kind == 'team_lead_requirement':
        return rule.get('count_scope', 'duty') == 'duty'
    if kind == 'max_hours':
        return rule.get('window', 'week') in {'day', 'week', 'rolling'}
    if kind == 'max_duties':
        return (rule.get('window', 'week') in {'day', 'week', 'rolling'}
                and rule.get('group_by', 'all') in {'all', 'weekday'})
    if kind == 'block_quota':
        return not rule.get('exclude_fixed_schedule')
    if kind == 'allocation_preference':
        return (not rule.get('session_priority')
                and not rule.get('first_trainee_places')
                and rule.get('trainee_place') is None
                and not rule.get('strict_weekly_group'))
    return True


def best_order_key(week_hours, rota_hours, person_id, session_id):
    """Rank rounded weekly/rota hours, then a per-session stable shuffle of person ids."""
    return round(week_hours, 1), round(rota_hours, 1), sha256(f'{session_id}:{person_id}'.encode()).hexdigest()


def _quota_balance_finding(finding):
    from packages.domain.fairness import parse_quota_goal_id
    return (finding['code'] == 'BALANCE_GOAL'
            and parse_quota_goal_id((finding.get('detail') or {}).get('goal_id')) is not None)


def _quota_finding(finding):
    return (finding['code'].startswith('QUOTA_') or finding['code'] == 'TARGET_OVERRIDE_STALE'
            or quota_deviation_direction(finding) is not None or _quota_balance_finding(finding))


def _standalone_balance_finding(finding):
    return finding['code'] in {'BALANCE_GOAL', 'BALANCE_PAIR'} and not _quota_balance_finding(finding)


def _unresolved_quota_finding(finding):
    return (finding['severity'] == 'error' and _quota_finding(finding)
            and quota_deviation_direction(finding) is None)


def _quotas_complete(check):
    return (check.get('quota_report') or {}).get('complete', True)


def _with_unresolved_quotas(findings, *checks):
    """An incomplete report cannot certify a fill, even when it repeats a baseline error."""
    unresolved = {_candidate_finding_key(row): row for check in checks
                  if not _quotas_complete(check)
                  for row in finding_observations(check) if _unresolved_quota_finding(row)}
    return ([*unresolved.values(), *(row for row in findings if _candidate_finding_key(row) not in unresolved)]
            if unresolved else findings)


def _candidate_finding_key(finding):
    """Keep the complete checked constraint identity, including session-only findings."""
    detail = finding.get('detail') or {}
    # Keep the rule, line/slot, interval and bucket while the measured attendance can change.
    detail_identity = {key: value for key, value in detail.items() if key not in {
        'actual', 'amount', 'difference', 'required', 'available', 'maximum', 'scheduled',
        'required_hours', 'actual_hours', 'capacity', 'scheduled_sessions', 'trainees',
        'qualified_supervisors', 'available_upper_bound', 'available_eligible', 'display', 'rule_tier'}}
    if finding.get('code') == 'UNAVAILABLE':
        # Leave classification is optional explanation metadata from explain_findings=True,
        # not a separate absence; stored checks and candidate trials must share one key.
        detail_identity.pop('classification', None)
        detail_identity.pop('leave_shift_ids', None)
    if (direction := quota_deviation_direction(finding)) is not None:
        # Staffing changes assignments in a fixed rota: the effective threshold and direction identify the bound;
        # per-assignment attribution varies as duties are added or removed.
        for field in ('affected_shift_ids', 'contributing_assignments'):
            detail_identity.pop(field, None)
        detail_identity.update(amount=detail.get('amount'), direction=direction)
    if _quota_balance_finding(finding):
        detail_identity.pop('planned', None)
    # Window and duty-pair findings cite a focused duty; their window or explicit pair identifies the obligation.
    cited = (direction is not None
             or finding.get('code') in {'MAX_DUTIES', 'MAX_HOURS', 'CONSECUTIVE_DAYS', 'CONSECUTIVE_WEEKENDS'}
             or {'previous_shift_id', 'next_shift_id'} <= detail.keys()
             or {'from_shift_id', 'to_shift_id'} <= detail.keys())
    shift_id = None if cited else finding.get('shift_id')
    return (finding.get('code'), finding.get('rule_id'), shift_id, finding.get('person_id'),
            finding.get('start'), finding.get('end'), detail.get('line'), detail.get('slot'),
            counting_key(detail), snapshot_hash(detail_identity))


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


def _new_candidate_findings(before, after):
    """Return new/worsened observations; existing baseline errors do not block a candidate."""
    from packages.domain.feasibility import compare_findings
    from packages.domain.generation import COVERAGE_CODES
    before_rows = list(finding_observations(before))
    after_rows = list(finding_observations(after))
    coverage = lambda row: row.get('code') in COVERAGE_CODES and row.get('severity') == 'error'
    def compared_together(row):
        return coverage(row) or _standalone_balance_finding(row)

    def shared_rows(rows):
        for row in rows:
            if not compared_together(row):
                continue
            detail = row.get('detail') or {}
            if row['code'] == 'SUPERVISION_GAP' and {'required', 'available'} <= detail.keys():
                # Raw supervision counts duplicate the canonical measures, not the constraint identity.
                row = {**row, 'detail': {key: value for key, value in detail.items()
                                        if key not in {'trainees', 'qualified_supervisors'}}}
            yield row
    originals = {_candidate_finding_key(row): row for row in after_rows if coverage(row)}
    shared_after = list(shared_rows(after_rows))
    # These comparisons keep the session ID even when attendance splits an interval.
    shared_sessions = {row.get('shift_id') for row in shared_after}
    # Coverage intervals may split or merge when a leave boundary disappears. Compare their measures over the
    # complete constraint span so a partial improvement is not mistaken for a new safety problem.
    shared = compare_findings(
        {'findings': list(shared_rows(row for row in before_rows if row.get('shift_id') in shared_sessions)),
         '_plain_findings': True},
        {'findings': shared_after, '_plain_findings': True},
        severities=('error', 'warning'), protect_intervals=True)['new_or_worse_findings']
    remaining = {}
    measured_remaining = defaultdict(list)
    subjects = {(row['code'], row.get('person_id')) for row in after_rows}
    for row in before_rows:
        severity = row.get('severity')
        if ((row['code'], row.get('person_id')) not in subjects or compared_together(row)
                or severity not in {'error', 'warning'}):
            continue
        key = _candidate_finding_key(row), severity
        if _quota_finding(row):
            measured_remaining[key].append(row)
        else:
            remaining[key] = row

    def deficit(row):
        detail = row.get('detail') or {}
        if isinstance(difference := detail.get('difference'), (int, float)):
            return abs(difference)
        if _quota_balance_finding(row):
            expected, actual = detail.get('expected'), detail.get('actual')
            if isinstance(expected, (int, float)) and isinstance(actual, (int, float)):
                return abs(expected - actual)
        return 0

    # Match the closest sufficient baseline observation first, even when the observations arrive out of order.
    for observations in measured_remaining.values():
        if len(observations) > 1:
            observations.sort(key=deficit)

    def worsens(old, finding, key):
        return compare_findings(
            {'findings': [{**old, 'shift_id': key[0][2]}]},
            {'findings': [{**finding, 'shift_id': key[0][2]}]},
            severities=(finding['severity'],))['new_or_worse_findings']

    new = []
    for finding in after_rows:
        if finding.get('severity') not in {'error', 'warning'}:
            continue
        if compared_together(finding):
            continue
        key = (_candidate_finding_key(finding), finding.get('severity'))
        if _quota_finding(finding):
            matches = measured_remaining.get(key, [])
            match = next((i for i, previous in enumerate(matches) if not worsens(previous, finding, key)), None)
            if match is None:
                new.append(finding)
            else:
                matches.pop(match)
        elif (old := remaining.pop(key, None)) is None or worsens(old, finding, key):
            new.append(finding)
    return [*new, *({**originals[_candidate_finding_key(row)], 'change': row['change']}
                   if coverage(row) else row for row in shared)]


def candidate_status(findings):
    """Use one status vocabulary for every candidate trial consumer."""
    return 'blocked' if any(finding['severity'] == 'error' for finding in findings) else 'warn' if findings else 'ok'


def _resolves_target(check, resolution_keys):
    from packages.domain.feasibility import _comparison_parts

    for finding in finding_observations(check):
        key, _, _, missing_measure = _comparison_parts(finding)
        if key in resolution_keys:
            return False
        if missing_measure and finding['severity'] == 'error':
            return None
    return True


def _current_validation_view(workspace, source, options):
    """Return a read-only view of stored validation only when its evaluator contract is current."""
    from .rota_summary import reusable_check
    check = getattr(workspace, 'validation', None)
    if not reusable_check(check, source.get('fingerprint'), options):
        return None
    if {row['shift_id'] for row in check.get('coverage', ())} != set(source.get('focus_ids', ())):
        return None
    return check


def _current_validation(workspace, source, options):
    """Return complete stored evidence only when its evaluator contract is current.

    Why/fill-options are read-only decision support.  A current rota check is
    already the authoritative result of the same validator, so repeating a
    full-rota evaluation here only adds latency.  Partial, stale, or legacy
    evidence deliberately falls back to the normal evaluator.
    """
    check = _current_validation_view(workspace, source, options)
    return copy.deepcopy(check) if check is not None else None


def _index_stored_validation(validation):
    """Index stored validation findings once per unchanged check for O(1) per-person baseline lookup."""
    by_person = defaultdict(list)
    shift_person_errors = defaultdict(list)
    for row in finding_observations(validation):
        severity = row.get('severity')
        if severity not in {'error', 'warning'}:
            continue
        code = row.get('code')
        if code in {'BALANCE_GOAL', 'BALANCE_PAIR'} or _quota_finding(row):
            continue
        pid = row.get('person_id')
        if pid is not None:
            by_person[pid].append(row)
            if severity == 'error' and (sid := row.get('shift_id')) is not None:
                shift_person_errors[sid].append(row)
    return dict(by_person), dict(shift_person_errors)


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


def _staffing_index_key(db, actor, workspace):
    """Complete tenant/department/input currency key for process-local staffing index reuse."""
    if (not hasattr(db, 'get_bind')
            or _in_write_transaction(db)
            or db.info.get('_planning_preparation') is not None):
        return None, None
    stamp = preparation_stamp(db, workspace)
    if not currency_match(stamp, stamp):
        return None, None
    from apps.api.settings import quota_policy_limit
    from packages.domain import quotas as _quotas
    dept_ids = [row[0] for row in stamp['department_revisions']]
    active_policies_stamp = tuple(db.execute(
        select(m.Policy.id, m.Policy.revision, m.Policy.status, m.Policy.active)
        .where(m.Policy.department_id.in_(dept_ids), m.Policy.status.in_(('active', 'proposed')))
        .order_by(m.Policy.id)
    ).all())
    external_schedule_stamp = tuple(db.execute(
        select(m.Publication.id, m.Publication.workspace_id, m.Publication.current, m.Publication.effective_until)
        .where(m.Publication.department_id.in_(dept_ids))
        .order_by(m.Publication.id)
    ).all())
    shift_stamp = tuple(db.execute(
        select(func.count(m.Shift.id), func.min(m.Shift.id), func.max(m.Shift.id), func.max(m.Shift.revision))
        .where(m.Shift.workspace_id == workspace.id)
    ).one())
    change_list_row = db.execute(
        select(m.PublicationChangeList.id, m.PublicationChangeList.revision)
        .where(m.PublicationChangeList.workspace_id == workspace.id)
    ).one_or_none()
    change_list_stamp = (change_list_row.id, change_list_row.revision) if change_list_row is not None else None
    quota_limits = (quota_policy_limit(), _quotas.MAX_POLICIES, _quotas.MAX_ROWS,
                    _quotas.MAX_SUBJECTS, _quotas.MAX_SUBJECT_CONTEXTS)
    engine_ref, pool_ref = _engine_refs(db)
    key = (
        engine_ref,
        actor.organisation_id,
        actor.department_id,
        workspace.id,
        workspace.revision,
        snapshot_hash(_json_safe_stamp(stamp)),
        active_policies_stamp,
        external_schedule_stamp,
        shift_stamp,
        change_list_stamp,
        quota_limits,
        pool_ref,
    )
    return key, (stamp.get('event_local_date'), dept_ids)


def _checkout_staffing_index(base_index, *, target_shift=None):
    """Check out an isolated, request-local shallow view of a cached people_index without mutating the cached entry."""
    fast = dict(base_index['fast'])
    for cache_key in ('_restriction_interval_cache', '_scope_matches_cache',
                      '_coverage_availability_cache', '_candidate_absence_cache',
                      '_qualification_failures_cache', '_participation_cache',
                      '_categories_cache', '_capabilities_cache', '_series_candidate_cache',
                      '_staffing_selection_cache', '_policy_applies_cache', '_scope_interval_cache',
                      '_line_index_cache', '_bucket_keys_cache', '_cover_trigger_cache',
                      '_restriction_index_cache', '_allocation_match_cache', '_workload_matches_cache',
                      '_workload_normalization_cache', '_distribution_cache', '_assignment_presence_cache',
                      '_date_set_cache', '_leadership_cache', '_person_dates_cache'):
        fast[cache_key] = {}
    checked_out = {
        **base_index,
        'fast': fast,
        'loads': {},
        'dates': {},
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


def _get_staffing_bundle(db, actor, workspace):
    """Return cached immutable draft snapshot + prebuilt people_index for consecutive staffing clicks."""
    key, event_meta = _staffing_index_key(db, actor, workspace)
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
    source = domain_snapshot(db, workspace, include_manifest_sources=False)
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
    change_list = (
        db.scalar(select(m.PublicationChangeList.id).where(m.PublicationChangeList.workspace_id == workspace.id))
        is not None
    )
    shifts_by_id = {row['id']: row for row in source['shifts'] if row.get('workspace_id') == workspace.id}
    base_index = people_index(source)
    event_local_date, dept_ids = event_meta if event_meta is not None else (None, None)
    event_window = _snapshot_event_window(workspace, source) if can_cache else None
    has_recurring_events = bool(
        can_cache and (
            event_local_date is not None
            or _has_recurring_blocking_events(db, dept_ids, event_window)
        )
    )
    weight_bytes = _estimate_snapshot_bytes(source, with_index=True) if can_cache else 0
    entry = {
        'source': source,
        'focus_ids': focus_ids,
        'shifts_by_id': shifts_by_id,
        'department_people': department_people,
        'change_list': change_list,
        'safety': safety,
        'base_index': base_index,
        'cached_at': cached_at,
        'event_window': event_window,
        'has_recurring_events': has_recurring_events,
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


def cached_supervisor_context(db, actor, workspace, own_shifts, target):
    """Reuse the cached draft snapshot for supervisor options when no new catalogue refs or publication scope apply."""
    if getattr(workspace, 'base_publication_id', None) is not None:
        return None
    key, _ = _staffing_index_key(db, actor, workspace)
    if key is None:
        return None
    with _STAFFING_INDEX_LOCK:
        entry = _lru_get(_STAFFING_INDEX_CACHE, key)
    if entry is None:
        return None
    if not _cached_events_current(
            db, workspace,
            cached_at=entry['cached_at'],
            event_window=entry['event_window'],
            has_recurring_events=entry['has_recurring_events']):
        with _STAFFING_INDEX_LOCK:
            _STAFFING_INDEX_CACHE.pop(key, None)
        return None
    base_source = entry['source']
    saved_target = entry['shifts_by_id'].get(target['id'])
    if (saved_target is None
            or target['assignment_type_id'] != saved_target['assignment_type_id']
            or target.get('location_id') != saved_target.get('location_id')
            or target.get('type_snapshot') != saved_target.get('type_snapshot')
            or target['assignment_type_id'] not in base_source['types']
            or (target.get('location_id') and target['location_id'] not in base_source['locations'])
            or not set(target.get('service_ids', ())) <= base_source['services'].keys()
            or not all(p['person_id'] in base_source['people']
                       for row in own_shifts for p in row['participants'])):
        return None
    # Dynamic series state needs with_series_state if the draft contains any unfrozen series shift.
    if any(row.get('series_id') and not row.get('series_state_frozen') for row in own_shifts):
        return None
    # Ensure target stays within the workspace's date span so external schedule bounds remain valid.
    from datetime import date
    from packages.domain.time import aware, local_midnight
    zone = base_source['organisation']['timezone']
    ws_start = local_midnight(date.fromisoformat(str(workspace.starts_on)), zone)
    ws_end = local_midnight(date.fromisoformat(str(workspace.ends_on)), zone)
    if aware(target['start']) < ws_start or aware(target['end']) > ws_end:
        return None
    external_shifts = [row for row in base_source['shifts'] if row.get('workspace_id') != workspace.id]
    combined = [*own_shifts, *external_shifts]
    source = {**base_source, 'shifts': combined,
              'focus_ids': [row['id'] for row in own_shifts]}
    # Fast incremental checkout when only one existing live shift changed participants (the common editor case).
    base_index = entry['base_index']
    tid = target['id']
    if (tid in base_index['by_id'] and not inactive(target)
            and len(own_shifts) == len(entry['shifts_by_id'])
            and target['start'] == base_index['by_id'][tid]['start']
            and target['end'] == base_index['by_id'][tid]['end']
            and all(row['id'] in entry['shifts_by_id']
                    and (row['id'] == tid or row == entry['shifts_by_id'][row['id']])
                    for row in own_shifts)):
        old_shift = base_index['by_id'][tid]
        checked_out = _checkout_staffing_index(base_index)
        fast = checked_out['fast']
        fast['shifts'] = combined
        fast['focus_ids'] = source['focus_ids']
        fast['_supervision_commitments'] = _trial_supervision_commitments(fast, old_shift, target['participants'])
        checked_out['live'] = [target if row['id'] == tid else row for row in base_index['live']]
        checked_out['by_id'] = {**base_index['by_id'], tid: target}
        checked_out['times'] = {**base_index['times'], tid: (aware(target['start']), aware(target['end']))}
        affected = ({p['person_id'] for p in old_shift['participants']}
                    | {p['person_id'] for p in target['participants']})
        new_duties = dict(base_index['duties'])
        for pid in affected:
            kept_rows = [d for d in base_index['duties'].get(pid, ()) if d[0]['id'] != tid]
            for p in target['participants']:
                if p['person_id'] == pid:
                    kept_rows.append((target, p, aware(p['start']), aware(p['end'])))
            if kept_rows:
                kept_rows.sort(key=lambda d: (d[0]['start'], checked_out['order'][d[0]['id']]))
                new_duties[pid] = kept_rows
            else:
                new_duties.pop(pid, None)
        checked_out['duties'] = new_duties
        return source, checked_out
    return source, people_index(source)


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


def _staffing_index_key(db, actor, workspace):
    """Complete tenant/department/input currency key for process-local staffing index reuse."""
    if (not hasattr(db, 'get_bind')
            or _in_write_transaction(db)
            or db.info.get('_planning_preparation') is not None):
        return None, None
    stamp = preparation_stamp(db, workspace)
    if not currency_match(stamp, stamp):
        return None, None
    from apps.api.settings import quota_policy_limit
    from packages.domain import quotas as _quotas
    dept_ids = [row[0] for row in stamp['department_revisions']]
    active_policies_stamp = tuple(db.execute(
        select(m.Policy.id, m.Policy.revision, m.Policy.status, m.Policy.active)
        .where(m.Policy.department_id.in_(dept_ids), m.Policy.status.in_(('active', 'proposed')))
        .order_by(m.Policy.id)
    ).all())
    external_schedule_stamp = tuple(db.execute(
        select(m.Publication.id, m.Publication.workspace_id, m.Publication.current, m.Publication.effective_until)
        .where(m.Publication.department_id.in_(dept_ids))
        .order_by(m.Publication.id)
    ).all())
    shift_stamp = tuple(db.execute(
        select(func.count(m.Shift.id), func.min(m.Shift.id), func.max(m.Shift.id), func.max(m.Shift.revision))
        .where(m.Shift.workspace_id == workspace.id)
    ).one())
    change_list_row = db.execute(
        select(m.PublicationChangeList.id, m.PublicationChangeList.revision)
        .where(m.PublicationChangeList.workspace_id == workspace.id)
    ).one_or_none()
    change_list_stamp = (change_list_row.id, change_list_row.revision) if change_list_row is not None else None
    quota_limits = (quota_policy_limit(), _quotas.MAX_POLICIES, _quotas.MAX_ROWS,
                    _quotas.MAX_SUBJECTS, _quotas.MAX_SUBJECT_CONTEXTS)
    engine_ref, pool_ref = _engine_refs(db)
    key = (
        engine_ref,
        actor.organisation_id,
        actor.department_id,
        workspace.id,
        workspace.revision,
        snapshot_hash(_json_safe_stamp(stamp)),
        active_policies_stamp,
        external_schedule_stamp,
        shift_stamp,
        change_list_stamp,
        quota_limits,
        pool_ref,
    )
    return key, (stamp.get('event_local_date'), dept_ids)


def _checkout_staffing_index(base_index, *, target_shift=None):
    """Check out an isolated, request-local shallow view of a cached people_index without mutating the cached entry."""
    fast = dict(base_index['fast'])
    for cache_key in ('_restriction_interval_cache', '_scope_matches_cache',
                      '_coverage_availability_cache', '_candidate_absence_cache',
                      '_qualification_failures_cache', '_participation_cache',
                      '_categories_cache', '_capabilities_cache', '_series_candidate_cache',
                      '_staffing_selection_cache', '_policy_applies_cache', '_scope_interval_cache',
                      '_line_index_cache', '_bucket_keys_cache', '_cover_trigger_cache',
                      '_restriction_index_cache', '_allocation_match_cache', '_workload_matches_cache',
                      '_workload_normalization_cache', '_distribution_cache', '_assignment_presence_cache',
                      '_date_set_cache', '_leadership_cache', '_person_dates_cache'):
        fast[cache_key] = {}
    checked_out = {
        **base_index,
        'fast': fast,
        'loads': {},
        'dates': {},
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


def _get_staffing_bundle(db, actor, workspace):
    """Return cached immutable draft snapshot + prebuilt people_index for consecutive staffing clicks."""
    key, event_meta = _staffing_index_key(db, actor, workspace)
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
    source = domain_snapshot(db, workspace, include_manifest_sources=False)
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
    change_list = (
        db.scalar(select(m.PublicationChangeList.id).where(m.PublicationChangeList.workspace_id == workspace.id))
        is not None
    )
    shifts_by_id = {row['id']: row for row in source['shifts'] if row.get('workspace_id') == workspace.id}
    base_index = people_index(source)
    event_local_date, dept_ids = event_meta if event_meta is not None else (None, None)
    event_window = _snapshot_event_window(workspace, source) if can_cache else None
    has_recurring_events = bool(
        can_cache and (
            event_local_date is not None
            or _has_recurring_blocking_events(db, dept_ids, event_window)
        )
    )
    weight_bytes = _estimate_snapshot_bytes(source, with_index=True) if can_cache else 0
    entry = {
        'source': source,
        'focus_ids': focus_ids,
        'shifts_by_id': shifts_by_id,
        'department_people': department_people,
        'change_list': change_list,
        'safety': safety,
        'base_index': base_index,
        'cached_at': cached_at,
        'event_window': event_window,
        'has_recurring_events': has_recurring_events,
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


def cached_supervisor_context(db, actor, workspace, own_shifts, target):
    """Reuse the cached draft snapshot for supervisor options when no new catalogue refs or publication scope apply."""
    if getattr(workspace, 'base_publication_id', None) is not None:
        return None
    key, _ = _staffing_index_key(db, actor, workspace)
    if key is None:
        return None
    with _STAFFING_INDEX_LOCK:
        entry = _lru_get(_STAFFING_INDEX_CACHE, key)
    if entry is None:
        return None
    if not _cached_events_current(
            db, workspace,
            cached_at=entry['cached_at'],
            event_window=entry['event_window'],
            has_recurring_events=entry['has_recurring_events']):
        with _STAFFING_INDEX_LOCK:
            _STAFFING_INDEX_CACHE.pop(key, None)
        return None
    base_source = entry['source']
    saved_target = entry['shifts_by_id'].get(target['id'])
    if (saved_target is None
            or target['assignment_type_id'] != saved_target['assignment_type_id']
            or target.get('location_id') != saved_target.get('location_id')
            or target.get('type_snapshot') != saved_target.get('type_snapshot')
            or target['assignment_type_id'] not in base_source['types']
            or (target.get('location_id') and target['location_id'] not in base_source['locations'])
            or not set(target.get('service_ids', ())) <= base_source['services'].keys()
            or not all(p['person_id'] in base_source['people']
                       for row in own_shifts for p in row['participants'])):
        return None
    # Dynamic series state needs with_series_state if the draft contains any unfrozen series shift.
    if any(row.get('series_id') and not row.get('series_state_frozen') for row in own_shifts):
        return None
    # Ensure target stays within the workspace's date span so external schedule bounds remain valid.
    from datetime import date
    from packages.domain.time import aware, local_midnight
    zone = base_source['organisation']['timezone']
    ws_start = local_midnight(date.fromisoformat(str(workspace.starts_on)), zone)
    ws_end = local_midnight(date.fromisoformat(str(workspace.ends_on)), zone)
    if aware(target['start']) < ws_start or aware(target['end']) > ws_end:
        return None
    external_shifts = [row for row in base_source['shifts'] if row.get('workspace_id') != workspace.id]
    combined = [*own_shifts, *external_shifts]
    source = {**base_source, 'shifts': combined,
              'focus_ids': [row['id'] for row in own_shifts]}
    # Fast incremental checkout when only one existing live shift changed participants (the common editor case).
    base_index = entry['base_index']
    tid = target['id']
    if (tid in base_index['by_id'] and not inactive(target)
            and len(own_shifts) == len(entry['shifts_by_id'])
            and target['start'] == base_index['by_id'][tid]['start']
            and target['end'] == base_index['by_id'][tid]['end']
            and all(row['id'] in entry['shifts_by_id']
                    and (row['id'] == tid or row == entry['shifts_by_id'][row['id']])
                    for row in own_shifts)):
        old_shift = base_index['by_id'][tid]
        checked_out = _checkout_staffing_index(base_index)
        fast = checked_out['fast']
        fast['shifts'] = combined
        fast['focus_ids'] = source['focus_ids']
        fast['_supervision_commitments'] = _trial_supervision_commitments(fast, old_shift, target['participants'])
        checked_out['live'] = [target if row['id'] == tid else row for row in base_index['live']]
        checked_out['by_id'] = {**base_index['by_id'], tid: target}
        checked_out['times'] = {**base_index['times'], tid: (aware(target['start']), aware(target['end']))}
        affected = ({p['person_id'] for p in old_shift['participants']}
                    | {p['person_id'] for p in target['participants']})
        new_duties = dict(base_index['duties'])
        for pid in affected:
            kept_rows = [d for d in base_index['duties'].get(pid, ()) if d[0]['id'] != tid]
            for p in target['participants']:
                if p['person_id'] == pid:
                    kept_rows.append((target, p, aware(p['start']), aware(p['end'])))
            if kept_rows:
                kept_rows.sort(key=lambda d: (d[0]['start'], checked_out['order'][d[0]['id']]))
                new_duties[pid] = kept_rows
            else:
                new_duties.pop(pid, None)
        checked_out['duties'] = new_duties
        return source, checked_out
    return source, people_index(source)


def _trial_supervision_commitments(data, shift, participants):
    """Update one session in the prepared commitment index without rescanning the rota."""
    from packages.domain.time import aware
    base = data.get('_supervision_commitments')
    if base is None:
        from packages.domain.validation import supervision_commitments
        return supervision_commitments({**data, 'shifts': [dict(row, participants=participants)
            if row['id'] == shift['id'] else row for row in data['shifts']]})
    sid = shift['id']
    people = {row['person_id'] for row in shift['participants']} | {row['person_id'] for row in participants}
    result = dict(base)
    for pid in people:
        rows = base.get(pid)
        if rows:
            filtered = [entry for entry in rows if entry[0] != sid]
            if filtered:
                result[pid] = filtered
            else:
                result.pop(pid, None)
        else:
            result.pop(pid, None)
    for participant in participants:
        pid = participant['person_id']
        entry = (sid, aware(participant['start']), aware(participant['end']))
        existing = result.get(pid)
        if existing is None:
            result[pid] = [entry]
        else:
            existing.append(entry)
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
    source = {**source, 'shifts': [{**row, 'closed': False, 'series_state_frozen': True} if row['id'] == shift['id'] else row for row in source['shifts']]}
    shift = next(row for row in source['shifts'] if row['id'] == value.shift_id)
    require(not shift['locked'] and not shift['cancelled'], 'ASSIGNMENT_LOCKED',
            'Explicitly unlock or reopen this draft session before staffing it', 409)
    replaced = None
    if value.replace_assignment_id:
        replaced = next((row for row in shift['participants'] if row['id'] == value.replace_assignment_id), None)
        require(replaced is not None, 'NOT_FOUND', 'Participant not found in this session', 404)
        slot = s.ParticipationInterval.model_validate({key: replaced[key] for key in
            s.ParticipationInterval.model_fields if key in replaced})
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
    source = prepare_assignment_trials(source)
    session_cache = {}
    baseline = evaluate(source, session_cache=session_cache)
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
        result = evaluate(trial, session_cache=session_cache)
        relevant = [finding for finding in result['findings']
                    if finding['person_id'] == person_id or finding['shift_id'] == shift['id']]
        rows.append({'person_id': person_id, 'display_name': candidate['display_name'],
            **({'supervision': plan} if plan else {}),
            'can_lead': not lead_failures, 'lead_failures': lead_failures,
            'whole_candidate_valid': result['valid'] and not (plan and plan['proposal'] is None), 'mandatory_findings_remaining': result['error_count'],
            'advisory_findings_remaining': result['warning_count'],
            'person_blockers': sum(f['severity'] == 'error' and f['person_id'] == person_id for f in result['findings']),
            'findings': relevant[:MAX_FINDINGS], 'findings_total': len(relevant), 'findings_partial': len(relevant) > MAX_FINDINGS})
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



QUALIFICATION_TEXT = {'PERSON_INACTIVE': 'Not an active person record.',
                      'MEMBERSHIP_MISSING': 'No department membership on this date.',
                      'RANK_NOT_ALLOWED': 'Their rank is not allowed on this duty.',
                      'PROGRAMME_MISSING': 'No active required programme membership on this date.'}
# One short, private-safe sentence per person blocker: candidate rows and the reason refusal both say it.
BLOCKER_TEXT = {
    'EXTERNAL_ROTATION': 'Away on a rotation during this duty.',
    'UNAVAILABLE': 'Known unavailability overlaps this duty.',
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
    source = bundle['source']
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
        index = _checkout_staffing_index(bundle['base_index'], target_shift=shift)
    if value.finding_key is not None:
        from .issues import issue_key  # issues also imports check_people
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
                        if issue_key(f) == value.finding_key and reaches(f)), None)
        require(finding is not None, 'ISSUE_GONE',
                'This issue is no longer current on this session; reload the rota check.', 409)
    # A publication's change list takes no override (publication.change has no reason for one); a draft's reasoned
    # assign (planning.write_shift) accepts one for anything but eligibility, so its fill panel offers it (RUL-E04).
    change_list = bundle['change_list']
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
            'slot': fill_slot(shift, replaced), 'source_fingerprint': source['fingerprint'],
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

    def ready_rows(rows):
        for row in rows:
            if id(row) in finalized:
                continue
            finalized.add(id(row))
            reasons = row['findings']
            refusal = next((i for i, f in enumerate(reasons)
                            if prohibits_override(row['person_id'], f)), None)
            row['override_allowed'] = refusal is None
            if refusal:
                reasons = [reasons[refusal], *reasons[:refusal], *reasons[refusal + 1:]]
                row['reason_short'] = candidate_reason_short({**row, 'findings': reasons},
                    timezone=source['organisation']['timezone'], types=source.get('types'))
            row['findings'] = reasons[:MAX_CANDIDATE_REASONS]
        # Every page uses the final row facts and the same best-fit ordering.
        return sorted(rows, key=lambda r: (order[r['status']], any(f['kind'] == 'NOT ELIGIBLE' for f in r['findings']),
                                          *best_order_key(r['week_hours'], r['rota_hours'], r['person_id'], shift['id'])))

    def page(rows, total):
        if progress:
            progress({**base, 'provisional_page': True, 'evaluated_count': len(rows), 'total': total,
                      'candidates': ready_rows(rows)})

    rows, _ = check_people(source, shift, replaced, candidates, index=index, finding=finding,
                          supervisor_person_id=value.supervisor_person_id, include_reason_short=True,
                          prohibits_override=prohibits_override, progress=page if progress else None, cancelled=cancelled)
    return {**base, 'evaluated_at': m.now().isoformat(), 'candidates': ready_rows(rows)}


def fill_slot(shift, replaced=None):
    """The exact participation checked and assigned, including a replacement's partial times."""
    slot = {'start': shift['start'], 'end': shift['end'], 'participation': 'staff', 'overtime': False, 'segments': []}
    return {key: replaced.get(key, value) for key, value in slot.items()} if replaced else slot


def fill_options_workspace(db, actor, value, *, queued=False):
    """Authorize the draft and revision on every job boundary."""
    require_role(actor, 'coordinator')
    options = (defer(m.Workspace.validation),) if queued else ()
    workspace = scoped(db, m.Workspace, value.workspace_id, actor, options=options)
    expected(workspace, value.expected_revision)
    require(workspace.status == 'draft', 'WORKFLOW_STATE', 'Staffing options apply only to a draft', 409)
    if queued:
        require(workspace.archived_at is None, 'WORKFLOW_STATE', 'This draft was discarded; restore it first', 409)
    return workspace


def _fill_options_scope(db, workspace, value):
    """Read one snapshot and resolve the exact replacement seat."""
    source = domain_snapshot(db, workspace, include_manifest_sources=False)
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


def fill_options_job_scope(db, actor, value: s.FillOptionsInput, *, reuse_projection=False):
    """Validate the queued request and bind it to its semantic fingerprint."""
    workspace = fill_options_workspace(db, actor, value, queued=True)
    # The opened schedule has already projected this fingerprint. Recurring
    # protected events may change the snapshot on the clock alone.
    if reuse_projection and assignment_stamp(db, workspace, value.shift_id):
        token = fingerprints(db, [workspace], checks={workspace.id: {}}, rebuild=lambda _: False, reload=False)
        if fingerprint := token.get(workspace.id):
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


def people_index(source):
    """What check_people reads about everyone, worked out once per rota: the live sessions and their times, each
    person's duties in session order with their times, each person's dated records and the active rules. Resolve
    issues' Replace checks many places on one rota and keeps the index current with `move_seat`."""
    from datetime import date, timedelta
    from packages.domain.recurrence import active_absence_closure_policies
    from packages.domain.time import aware, local_midnight
    from packages.domain.quotas import MAX_POLICIES, MAX_ROWS, applicable_policies
    from packages.domain.validation import (NOT_PERSON_RULES, index_person_rows, named_people, person_free,
                                            rotation_leave_findings, supervision_commitments)
    overrides = any(p['definition'].get('overrides') for p in source['policies'] if p['status'] == 'active' and p.get('active', True))
    fast = prepare_assignment_trials(source)
    for key in ('_restriction_interval_cache', '_scope_matches_cache',
                '_coverage_availability_cache', '_candidate_absence_cache',
                '_qualification_failures_cache', '_participation_cache',
                '_categories_cache', '_capabilities_cache', '_series_candidate_cache', '_staffing_selection_cache'):
        # Keep measured trial reuse inside this request-local snapshot only.
        fast[key] = {}
    fast.pop('_assignment_presence_cache', None)  # Multi-session indexes can try the same candidate with different times.
    # A read-only caller may have carried a private prepared index from an earlier snapshot; facts must be current.
    fast['_person_rows'] = index_person_rows(fast)
    fast['_supervision_commitments'] = supervision_commitments(fast)
    source = fast
    live = [row for row in source['shifts'] if not inactive(row)]
    by_id = {row['id']: row for row in live}
    duties = {}
    for row in live:
        for p in row['participants']:
            duties.setdefault(p['person_id'], []).append((row, p, aware(p['start']), aware(p['end'])))
    for mine in duties.values():
        mine.sort(key=lambda d: d[0]['start'])  # stable: session order within the same start
    rules = fast['policies']
    # Every check below carries each person's complete dated records, so what they hold when (conditions.change_points,
    # fairness.member_days) is worked out once per person: `dates`.
    # A check without cover reports a person's own rules, restrictions and quotas only for the people they name (the
    # validator's per-person loop, quota subjects): one person's check can leave out those naming only others. Quotas
    # only while the department's quotas are within the quota check's bounds (over them, it reports that instead), and
    # not when a rule overrides another: fairness goals read the rules before overrides, which copies already apply.
    quotas = applicable_policies(source) if source.get('workspace') else []
    fast['_quota_policies'] = quotas
    has_exclude_fixed_schedule_quota = any(
        p['definition']['rule'].get('exclude_fixed_schedule') for p in quotas
    )
    balance_goals = any(p['definition']['rule']['kind'] == 'balance_goal'
                        and p['definition']['rule']['metric'] != 'workload' for p in rules)
    bounded = len({p['id'] for p in quotas}) <= source.get('quota_policy_limit', MAX_POLICIES) and len(quotas) <= MAX_ROWS
    own = {'block_quota'} if bounded else set()
    personal = None if overrides else [(rule, named_people(rule['definition']['scope'])
                                        if rule['definition']['rule']['kind'] in own | {'restriction'}
                                        or rule['definition']['rule']['kind'] not in NOT_PERSON_RULES else None) for rule in rules]
    # Precompute per-policy counting views, rule-line tiers, and coverage boundary components once per rota
    # so per-candidate trials never repeat O(P * R) or O(P * rows) setup work.
    counted_by_policy = {id(policy): counting_views(fast, [policy]) for policy in rules} if personal is not None else None
    tier_by_policy = None
    if personal is not None:
        source_tiers = {}
        tier_by_policy = {}
        for policy in rules:
            line = policy.get('template_line') or {}
            sources = policy.get('_catalogue_sources')
            if sources is not None and id(sources) not in source_tiers:
                source_tiers[id(sources)] = {src['line']: src['tier'] for src in sources.values()}
            tier = source_tiers.get(id(sources), {}).get(line.get('line'))
            if tier is None:
                scope = policy['definition']['scope']
                tier = 3 if named_people(scope) else 1 if person_free(scope) else 2
            tier_by_policy[id(policy)] = ((reported_rule_id(policy), line.get('line'), line.get('slot')), tier)
    shared_policies = None
    shared_counted = None
    shared_tiers = None
    personal_by_person = None
    quota_personal_by_person = None
    restriction_by_person = None
    if personal is not None:
        shared_policies = []
        personal_by_person = defaultdict(list)
        quota_personal_by_person = defaultdict(list)
        restriction_by_person = defaultdict(list)
        for pos, (rule, named) in enumerate(personal):
            if named is None:
                shared_policies.append((pos, rule))
            else:
                kind = rule['definition']['rule']['kind']
                is_bq = kind == 'block_quota'
                is_restr = kind == 'restriction'
                for pid in named:
                    personal_by_person[pid].append((pos, rule))
                    if is_bq:
                        quota_personal_by_person[pid].append((pos, rule))
                    elif is_restr:
                        restriction_by_person[pid].append((pos, rule))
        shared_policy_list = [rule for _, rule in shared_policies]
        shared_counted = [v for rule in shared_policy_list for v in counted_by_policy[id(rule)]]
        shared_tiers = {k: v for rule in shared_policy_list for k, v in (tier_by_policy[id(rule)],)}
    else:
        shared_policy_list = None
    zone = fast['organisation']['timezone']
    midnight_cache = {}

    def _bound_midnight(value):
        cached = midnight_cache.get(value)
        if cached is None:
            parsed = date.fromisoformat(value) if isinstance(value, str) else value
            cached = midnight_cache[value] = local_midnight(parsed, zone)
        return cached

    static_rows = (fast.get('_duty_capabilities', {}).values(), fast.get('_duty_categories', {}).values(),
                   *(src.get(key, {}).values() for src in (fast, fast.get('_current_safety_scope_inputs') or {})
                     for key in ('categories', 'capabilities', 'programmes', 'cohorts', 'rotation_types')))
    static_boundary_dates = frozenset(_bound_midnight(r[field]) for rows in static_rows for r in rows
                                      for field in ('starts_on', 'ends_on') if r.get(field))
    person_boundary_dates = {}
    for name in ('memberships', 'programme_memberships', 'rotations', 'eligibilities', 'grants'):
        for pid, rows in fast['_person_rows'][name].items():
            for r in rows:
                for field in ('starts_on', 'ends_on'):
                    if value := r.get(field):
                        person_boundary_dates.setdefault(pid, set()).add(_bound_midnight(value))
    policy_boundary_dates = {}
    policy_clocks = {}
    all_policy_boundary_dates = set()
    for policy in rules:
        scope = policy['definition'].get('scope') or {}
        policy_clocks[id(policy)] = (tuple(scope.get('weekdays', range(7))),
                                     scope.get('start_time', '00:00'), scope.get('end_time', '24:00'))
        dates = tuple(_bound_midnight(policy[field]) for field in ('starts_on', 'ends_on') if policy.get(field))
        if dates:
            policy_boundary_dates[id(policy)] = dates
            all_policy_boundary_dates.update(dates)
    all_clocks = set(policy_clocks.values())
    static_and_all_policy_dates = static_boundary_dates | all_policy_boundary_dates
    all_person_dates = set().union(*person_boundary_dates.values()) if person_boundary_dates else set()
    fast['_trial_boundary_inputs'] = (sorted(static_and_all_policy_dates | all_person_dates),
                                      all_clocks)
    rotation_leave_by_person = None
    if 'rotation_leave_availability' in fast:
        rotation_leave_by_person = defaultdict(list)
        for row in fast['rotation_leave_availability']:
            rotation_leave_by_person[row['person_id']].append(row)
    rotation_leave_findings_by_person = defaultdict(list)
    for row in rotation_leave_findings(fast):
        if (rpid := row.get('person_id')) is not None:
            rotation_leave_findings_by_person[rpid].append(row)
    external_commitment_people = frozenset(
        pid for pid, rows in fast['_person_rows']['availability'].items()
        if any(r.get('kind') == 'external_commitment' for r in rows)
    )
    all_types_lead_safe = all(
        ((typ.get('definition') or {}).get('lead') or {}).get('count_scope', 'duty') == 'duty'
        for typ in (fast.get('types') or {}).values()
    )
    all_rules_partial_safe = (
        all_types_lead_safe
        and not has_exclude_fixed_schedule_quota
        and all(_policy_partial_safe(p) for p in rules)
    )
    has_lead_rules = False
    has_consecutive_days = False
    has_consecutive_weekends = False
    has_mandatory_spread = False
    has_mandatory_sup_max_duties = False
    pad_hours = 48.0
    for p in rules:
        if p['status'] != 'active':
            continue
        rule = p['definition']['rule']
        kind = rule['kind']
        severity = p['definition'].get('severity', 'mandatory')
        if kind == 'team_lead_requirement':
            has_lead_rules = True
        if kind == 'max_consecutive_days':
            has_consecutive_days = True
        if kind == 'max_consecutive_weekends':
            has_consecutive_weekends = True
        if kind == 'spread_evenly' and severity == 'mandatory':
            has_mandatory_spread = True
        if kind == 'max_duties' and rule.get('group_by') == 'supervisor' and severity == 'mandatory':
            has_mandatory_sup_max_duties = True
        if kind == 'min_rest':
            h_req = float(rule.get('hours', 0))
            pad_hours = max(pad_hours, h_req + 24.0)
        elif kind == 'travel_buffer':
            h_req = float(rule.get('minutes', 0)) / 60.0
            pad_hours = max(pad_hours, h_req + 24.0)
        elif kind in {'max_hours', 'max_duties'}:
            window = rule.get('window', 'week')
            if window == 'week':
                pad_hours = max(pad_hours, 8 * 24.0)
            elif window == 'rolling':
                pad_hours = max(pad_hours, (int(rule.get('window_days') or 7) + 2) * 24.0)
            elif window != 'day':
                pad_hours = max(pad_hours, 366 * 24.0)
    reusable_val = fast.get('_reusable_validation')
    stored_by_person, stored_shift_errors = (
        _index_stored_validation(reusable_val) if reusable_val is not None else (None, None)
    )
    from zoneinfo import ZoneInfo
    active_policy_ids = frozenset(p['id'] for p in rules)
    safety_policies = [p for p in rules
                       if p['definition'].get('severity', 'mandatory') == 'mandatory'
                       and p['definition']['rule']['kind'] in {'min_rest', 'travel_buffer', 'forbidden_transition'}]
    safety_shared_policies = []
    safety_personal_by_person = defaultdict(list)
    for pos, p in enumerate(safety_policies):
        named_s = named_people(p['definition']['scope'])
        if named_s is None:
            safety_shared_policies.append((pos, p))
        else:
            for pid in named_s:
                safety_personal_by_person[pid].append((pos, p))
    counting_policies_present = any(
        p['definition']['rule']['kind'] in {
            'block_quota', 'max_hours', 'max_duties', 'max_consecutive_days', 'max_consecutive_weekends'}
        and p['definition'].get('severity', 'mandatory') == 'mandatory'
        for p in rules
    )
    mandatory_weekend_policies = [
        p for p in fast['_counted_policies']
        if p['id'] in active_policy_ids
        and p['definition']['rule']['kind'] == 'max_consecutive_weekends'
        and p['definition'].get('severity', 'mandatory') == 'mandatory'
    ]
    person_category_ids = {
        pid: frozenset(r['category_id'] for r in rows if r.get('category_id'))
        for pid, rows in fast['_person_rows']['memberships'].items()
    }
    has_resources = bool(
        fast.get('resource_pools')
        or fast.get('operating_calendars')
        or fast.get('_preview_openings')
        or fast.get('_current_openings')
        or any(r.get('calendar_id') for r in (fast.get('services') or {}).values())
        or any(r.get('calendar_id') for r in (fast.get('locations') or {}).values())
        or any((t.get('definition') or {}).get('resources') for t in (fast.get('types') or {}).values())
    )
    return {
        'live': live, 'by_id': by_id, 'order': {row['id']: i for i, row in enumerate(live)},
        'times': {row['id']: (aware(row['start']), aware(row['end'])) for row in live},
        'duties': duties, 'rows_of': fast['_person_rows'], 'personal': personal, 'loads': {}, 'dates': {},
        'fast': fast, 'balance_goals': balance_goals,
        'zone': ZoneInfo(zone), 'zone_name': zone,
        'active_policy_ids': active_policy_ids,
        'safety_policies': safety_policies,
        'safety_shared_policies': safety_shared_policies,
        'safety_personal_by_person': dict(safety_personal_by_person),
        'counting_policies_present': counting_policies_present,
        'mandatory_weekend_policies': mandatory_weekend_policies,
        'person_category_ids': person_category_ids,
        'workspace_focus_set': frozenset(fast.get('focus_ids', ())),
        'counted_by_policy': counted_by_policy, 'tier_by_policy': tier_by_policy,
        'shared_policies': shared_policies, 'shared_policy_list': shared_policy_list,
        'shared_counted': shared_counted, 'shared_tiers': shared_tiers,
        'personal_by_person': dict(personal_by_person) if personal_by_person is not None else None,
        'quota_personal_by_person': dict(quota_personal_by_person) if quota_personal_by_person is not None else None,
        'restriction_by_person': dict(restriction_by_person) if restriction_by_person is not None else None,
        'static_boundary_dates': static_boundary_dates, 'person_boundary_dates': person_boundary_dates,
        'policy_boundary_dates': policy_boundary_dates, 'all_policy_boundary_dates': all_policy_boundary_dates,
        'static_and_all_policy_dates': static_and_all_policy_dates,
        'policy_clocks': policy_clocks, 'all_clocks': all_clocks,
        'rotation_leave_by_person': rotation_leave_by_person,
        'rotation_leave_findings_by_person': dict(rotation_leave_findings_by_person),
        'external_commitment_people': external_commitment_people,
        'all_rules_partial_safe': all_rules_partial_safe,
        'has_exclude_fixed_schedule_quota': has_exclude_fixed_schedule_quota,
        'has_lead_rules': has_lead_rules,
        'has_resources': has_resources,
        'has_absence_closures': bool(active_absence_closure_policies(fast)),
        'has_consecutive_days': has_consecutive_days,
        'has_consecutive_weekends': has_consecutive_weekends,
        'has_mandatory_spread': has_mandatory_spread,
        'has_mandatory_sup_max_duties': has_mandatory_sup_max_duties,
        'person_window_pad': timedelta(hours=pad_hours),
        'stored_findings_by_person': stored_by_person,
        'stored_shift_person_errors': stored_shift_errors,
    }


def _scoped_person_duties(index, pid, mine, start, end):
    """Subset of a person's duties that can interact with a trial at [start, end) under active person rules."""
    if (not mine or len(mine) <= 24 or not index.get('all_rules_partial_safe')
            or pid in index.get('external_commitment_people', ())):
        return mine
    from datetime import timedelta
    run_gap = (timedelta(days=14) if index.get('has_consecutive_weekends')
               else timedelta(days=3) if index.get('has_consecutive_days')
               else timedelta(0))
    # Always seed the search window wide enough to reach neighbouring weekend/day runs before scanning.
    pad = max(index['person_window_pad'], run_gap)
    lo, hi = start - pad, end + pad
    # Expand around immediate neighbours if they fall within the rule pad so focal windows stay complete.
    before_entry = None
    after_entry = None
    for entry in mine:
        if entry[2] < start:
            before_entry = entry
        elif entry[2] > start and after_entry is None:
            after_entry = entry
    if before_entry is not None and before_entry[3] >= lo:
        lo = min(lo, before_entry[2] - pad)
    if after_entry is not None and after_entry[2] <= hi:
        hi = max(hi, after_entry[3] + pad)
    first_idx = None
    last_idx = None
    for i, entry in enumerate(mine):
        if entry[3] >= lo and entry[2] <= hi:
            if first_idx is None:
                first_idx = i
            last_idx = i
    if first_idx is None:
        return []
    # Preserve full contiguous day/weekend runs touching the window.
    if run_gap:
        cur_lo = min(lo, mine[first_idx][2])
        while first_idx > 0 and mine[first_idx - 1][3] >= cur_lo - run_gap:
            first_idx -= 1
            cur_lo = min(cur_lo, mine[first_idx][2])
        cur_hi = max(hi, mine[last_idx][3])
        while last_idx + 1 < len(mine) and mine[last_idx + 1][2] <= cur_hi + run_gap:
            last_idx += 1
            cur_hi = max(cur_hi, mine[last_idx][3])
    return mine[first_idx:last_idx + 1]



def move_seat(index, shift, seat, person_id, supervisor_person_id=None):
    """Put `person_id` in `seat` of `shift` (a fresh place: no lead or fixing; only an explicitly checked supervisor) and keep `index` current."""
    from packages.domain.time import aware
    old = seat['person_id']
    entry = next((d for d in index['duties'].get(old, ()) if d[1] is seat), None)
    assert entry is not None and entry[0] is shift and entry[2:] == (aware(seat['start']), aware(seat['end'])), \
        'Replace preview requires an indexed seat whose interval has not changed'
    index['duties'][old].remove(entry)
    seat.update(person_id=person_id, supervisor_person_id=supervisor_person_id, team_lead=False, fixed=False)
    mine = index['duties'].setdefault(person_id, [])
    mine.append(entry)
    mine.sort(key=lambda d: (d[0]['start'], index['order'][d[0]['id']]))
    index['loads'].pop(old, None)
    index['loads'].pop(person_id, None)
    # Incrementally update the prepared commitment index for the two affected people only.
    base_comm = index['fast'].get('_supervision_commitments')
    if base_comm is not None and _validation_mod.supervision_commitments is _DEFAULT_SUPERVISION_COMMITMENTS:
        sid = shift['id']
        order_of = index['order']
        active_shift = not inactive(shift)
        for pid in {old, person_id}:
            updated = [(s_id, lo, hi) for s_id, lo, hi in base_comm.get(pid, ()) if s_id != sid]
            if active_shift:
                for p in shift['participants']:
                    if p['person_id'] == pid:
                        updated.append((sid, aware(p['start']), aware(p['end'])))
            if updated:
                updated.sort(key=lambda entry: order_of.get(entry[0], 0))
                base_comm[pid] = updated
            else:
                base_comm.pop(pid, None)
    else:
        index['fast']['_supervision_commitments'] = _validation_mod.supervision_commitments(index['fast'])
    index['fast'].pop('_reusable_validation', None)
    index['stored_findings_by_person'] = None
    index['stored_shift_person_errors'] = None
    index.pop('supervision_baseline', None)
    index.pop('supervision_partial_baselines', None)
    index.pop('near_supervision_commitments', None)
    index.pop('supervision_slot_info', None)
    index.pop('supervision_pool', None)
    index.pop('partial_session_baselines', None)
    index.pop('kept_shift_errors', None)
    index.pop('replacement_baseline_session_cache', None)
    index.pop('replacement_quota_baseline', None)
    index.pop('replacement_assignment_signature', None)
    for entry in index.get('replacement_quota_by_policy_set', {}).values():
        entry['dirty'].update((old, person_id))
    for name in ('replacement_person_baselines', 'replacement_weekend_baselines',
                 'partial_plain_person_baselines', 'partial_sup_person_baselines'):
        personal = index.get(name, {})
        for key in list(personal):
            if key[0] in {old, person_id}:
                personal.pop(key)


def supervision_pool_context(data, shift, kept):
    """The rota with only `kept` on `shift`: who could supervise a trainee added there (shared by options)."""
    from packages.domain.validation import supervision_commitments
    context = {**data, 'shifts': [dict(row, participants=kept) if row['id'] == shift['id'] else row
                                for row in data['shifts']]}
    # The prepared index changes only this session; a cancelled session holds no commitments.
    context['_supervision_commitments'] = (supervision_commitments(context) if inactive(shift)
                                           else _trial_supervision_commitments(data, shift, kept))
    return context, dict(shift, participants=kept)


# Caches that depend strictly on immutable snapshot facts (person rows, clocks, date sets, shift metadata)
# and never on participants, shift sets, or reduced policy lists. Stored strictly in a reduced-view-private
# dict on the checked-out index — NEVER shared with or written back into `full_data` (`index['fast']`).
_REDUCED_VIEW_INVARIANT_CACHES = (
    '_scope_interval_cache',
    '_scope_matches_cache',
    '_bucket_keys_cache',
    '_person_dates_cache',
    '_categories_cache',
    '_capabilities_cache',
    '_policy_applies_cache',
    '_workload_matches_cache',
)


def _isolate_snapshot_caches(data):
    """Return fresh empty dicts for every mutable `_*_cache` key on `data` (preserving read-only `_series_state_cache`)."""
    return {key: {} for key, val in data.items()
            if key.endswith('_cache') and key != '_series_state_cache' and isinstance(val, dict)}


def _build_reduced_view(index, base_data, trial_shifts, subject_people, *,
                        include_kept_policies=False, include_kept_restrictions=False,
                        trial_people=None, outgoing_ids=()):
    """Single canonical builder for reduced trial views in both plain and supervised paths.

    Starts from `{**base_data}` so every snapshot key (including internal keys like
    `_staffing_selection_source` and any future keys) is inherited automatically, isolates
    every mutable `_*_cache` dict so reduced-view checks can never write into caches shared
    with `base_data`, and always retains boundary dates/clocks from ALL active policies.
    """
    from packages.domain.validation import PERSON_ROWS, PersonRowsIndex
    if trial_people is not None:
        people = trial_people
    else:
        people = set(subject_people) | {p['person_id'] for row in trial_shifts for p in row['participants']}
    sorted_people = sorted(people)

    shared_policy_list = index.get('shared_policy_list')
    if shared_policy_list is not None:
        by_p_pol = index['personal_by_person']
        by_p_q = index['quota_personal_by_person']
        extras = {}
        if trial_people is not None:
            for p_key in subject_people:
                for pos, rule in by_p_pol.get(p_key, ()):
                    extras[pos] = rule
            if include_kept_policies or include_kept_restrictions:
                by_p_restr = index.get('restriction_by_person')
                if by_p_restr is None:
                    by_p_restr = by_p_pol
                for p_key in people:
                    for pos, rule in by_p_restr.get(p_key, ()):
                        extras[pos] = rule
        else:
            policy_people = (people | set(outgoing_ids)) if include_kept_policies else set(subject_people)
            for p_key in policy_people:
                for pos, rule in by_p_pol.get(p_key, ()):
                    extras[pos] = rule
            for p_key in outgoing_ids:
                for pos, rule in by_p_q.get(p_key, ()):
                    extras[pos] = rule
        if not extras:
            reduced_policies = shared_policy_list
            reduced_counted = index['shared_counted']
            reduced_tiers = index['shared_tiers']
        else:
            merged = sorted([*index['shared_policies'], *extras.items()], key=lambda item: item[0])
            reduced_policies = [rule for _, rule in merged]
            counted_by_policy = index['counted_by_policy']
            tier_by_policy = index['tier_by_policy']
            reduced_counted = [v for rule in reduced_policies for v in counted_by_policy[id(rule)]]
            reduced_tiers = {**index['shared_tiers'],
                             **{k: v for rule in extras.values() for k, v in (tier_by_policy[id(rule)],)}}
    elif index['personal'] is not None:
        keep_people = people | set(outgoing_ids)
        reduced_policies = [rule for rule, named in index['personal']
                            if named is None or (keep_people & named)]
        counted_by_policy = index.get('counted_by_policy')
        tier_by_policy = index.get('tier_by_policy')
        reduced_counted = ([v for rule in reduced_policies for v in counted_by_policy[id(rule)]]
                           if counted_by_policy is not None else counting_views(base_data, reduced_policies))
        reduced_tiers = ({k: v for rule in reduced_policies for k, v in (tier_by_policy[id(rule)],)}
                         if tier_by_policy is not None else base_data.get('_policy_group_tiers'))
    else:
        reduced_policies = base_data['policies']
        reduced_counted = base_data['_counted_policies']
        reduced_tiers = base_data.get('_policy_group_tiers')

    isolated_caches = _isolate_snapshot_caches(base_data)
    filtered_rows = {}
    reduced_person_rows = None
    if trial_people is not None:
        # Partial path keeps complete read-only `_person_rows` (O(1), never missing any person),
        # so strictly reduced-view-private invariant caches are exact and never touch `full_data`.
        private_caches = index.get('_reduced_view_caches')
        if private_caches is None:
            private_caches = {key: {} for key in _REDUCED_VIEW_INVARIANT_CACHES}
            index['_reduced_view_caches'] = private_caches
        for key, cache_dict in private_caches.items():
            isolated_caches[key] = cache_dict
    else:
        # Non-partial fallback matches canonical reduced-audience semantics and isolates every cache.
        rows_of = index['rows_of']
        person_rows_map = {}
        person_rows_len = {}
        for name in PERSON_ROWS:
            by_p = rows_of[name]
            if not by_p:
                if name in base_data:
                    filtered_rows[name] = []
                person_rows_map[name] = {}
                person_rows_len[name] = 0
                continue
            sub = {}
            flat = []
            for person in sorted_people:
                rows_p = by_p.get(person)
                if rows_p:
                    sub[person] = rows_p
                    flat.extend(rows_p)
            if name in base_data:
                filtered_rows[name] = flat
            person_rows_map[name] = sub
            person_rows_len[name] = len(flat) if name in base_data else 0
        reduced_person_rows = PersonRowsIndex(person_rows_map, person_rows_len)

    view = {
        **base_data,
        **isolated_caches,
        **filtered_rows,
        'policies': reduced_policies,
        '_active_policies': reduced_policies,
        '_counted_policies': reduced_counted,
        '_fair_share_eligibility_policies': index['fast']['policies'],
        '_staffing_selection_source': index['fast'],
    }
    if reduced_person_rows is not None:
        view['_person_rows'] = reduced_person_rows
    if reduced_tiers is not None:
        view['_policy_group_tiers'] = reduced_tiers
    base_dates = index.get('static_and_all_policy_dates')
    if base_dates is not None:
        person_dates_map = index['person_boundary_dates']
        b_dates = set(base_dates)
        for person_key in people:
            if dates := person_dates_map.get(person_key):
                b_dates.update(dates)
        view['_trial_boundary_inputs'] = (sorted(b_dates), index['all_clocks'])
    if (rot_leave := index.get('rotation_leave_by_person')) is not None:
        view['rotation_leave_availability'] = [row for person in sorted_people for row in rot_leave.get(person, ())]
    return view


def supervision_plan(index, shift, kept, candidate, info, *, selected=None, retain=False, resolution_keys=None,
                     require_proposal=False, quota_scope=None, check_quota_baseline=None,
                     quota_source_fn=None, outgoing_changes_fn=None, replaced=None, defer_warn_quota=False,
                     choices_only=False):
    """One named association, checked in the complete roster; never move any other seat."""
    from packages.domain.feasibility import compare_findings
    from packages.domain.participation import presence_intervals
    from packages.domain.time import aware, overlaps
    from packages.domain.validation import (_effective_type_definition_view,
                                            applicable_restriction_intervals, attached_to, authority_intervals,
                                            blocking_restrictions, categories_for, coverage_boundaries,
                                            coverage_boundary_inputs, coverage_eligible, is_trainee, policy_applies,
                                            qualified_supervisor, rule_coverage_people, safety_scope_inputs,
                                            supervision_capacity, supervision_limit_policies, trainee_cap,
                                            trainee_intervals)
    data = index['fast']
    intervals = trainee_intervals(data, shift, candidate)
    if not intervals:
        return None
    if quota_scope is not None:
        # A change list's saved scope describes earlier amendments, not this replacement.
        saved_scope = {'person_rule_subjects', 'quota_subjects', 'quota_dates', '_published_session_checks'}
        data = {key: value for key, value in data.items() if key not in saved_scope}
    cache = index.setdefault('supervision_session_cache', {})
    trial_cache = index.setdefault('supervision_trial_cache', {})
    setup_cache = index.setdefault('supervision_setup_cache', {})
    if '_trial_boundary_inputs' not in data:
        if 'supervision_boundary_inputs' not in index:
            index['supervision_boundary_inputs'] = coverage_boundary_inputs(data)
        data = {**data, '_trial_boundary_inputs': index['supervision_boundary_inputs']}
    by_id = index.get('by_id') or {row['id']: row for row in index['live']}
    order_of = index['order']
    near_cache = index.setdefault('near_cache', {})
    shift_start, shift_end = aware(shift['start']), aware(shift['end'])
    near_ids = near_cache.get(shift['id'])
    if near_ids is None:
        near_ids = frozenset(sid for sid, (a, b) in index['times'].items() if a < shift_end and shift_start < b) | {shift['id']}
        near_cache[shift['id']] = near_ids
    duties = index['duties']
    rows_of = index['rows_of']
    cand_pid = candidate['person_id']
    candidate_mine = duties.get(cand_pid, ())
    candidate_own = {d[0]['id'] for d in candidate_mine}
    kept_own = {d[0]['id'] for p in kept for d in duties.get(p['person_id'], ())}
    outgoing_ids = {p['person_id'] for p in shift['participants']} - {p['person_id'] for p in kept}
    other_near_ids = near_ids - {shift['id']}
    outgoing_in_other_near = bool(outgoing_ids and other_near_ids and any(
        d[0]['id'] in other_near_ids for opid in outgoing_ids for d in duties.get(opid, ())
    ))
    ws_focus_set = index.get('workspace_focus_set')
    can_partial = (
        len(by_id) > 2
        and (ws_focus_set is None or len(ws_focus_set) > 2)
        and bool(index.get('all_rules_partial_safe'))
        and quota_scope is not None
        and not retain
        and quota_source_fn is not None
        and shift['id'] in by_id
        and not (near_ids & candidate_own)
        and not outgoing_in_other_near
        and not (data.get('quota_context') or {}).get('limit_exceeded')
    )

    def _ordered_shifts(shift_ids, replacement_target=None):
        ids = shift_ids & by_id.keys()
        return [replacement_target if replacement_target is not None and sid == shift['id'] else by_id[sid]
                for sid in sorted(ids, key=order_of.__getitem__)]

    def _filtered_view(base_data, trial_shifts, subject_people, extra_people=(), *, trial_people=None,
                       include_kept_restrictions=False):
        return _build_reduced_view(index, base_data, trial_shifts, subject_people,
                                   include_kept_restrictions=include_kept_restrictions,
                                   trial_people=trial_people, outgoing_ids=outgoing_ids)

    def _fast_pairing_choices(ordered_supervisors):
        """Precompute this shift's supervision pool, capacities and limits once per shift (0 evaluate() calls)."""
        if (len(by_id) <= 2
                or not index.get('all_rules_partial_safe')
                or evaluate is not _DEFAULT_EVALUATE
                or index.get('has_mandatory_spread') or index.get('has_mandatory_sup_max_duties')
                or candidate.get('segments') or shift['id'] not in by_id
                or aware(candidate['start']) != shift_start or aware(candidate['end']) != shift_end):
            return None
        # Any interior date, absence, restriction or duty boundary for the candidate falls back to canonical pairing trial.
        cand_dates = index.get('person_boundary_dates', {}).get(cand_pid)
        if cand_dates and any(shift_start < t < shift_end for t in cand_dates):
            return None
        if any(shift_start < aware(r['start']) < shift_end or shift_start < aware(r['end']) < shift_end
               for r in rows_of['availability'].get(cand_pid, ())):
            return None
        if any(shift_start < a < shift_end or shift_start < b < shift_end for _, _, a, b in candidate_mine):
            return None
        for policy in blocking_restrictions(data, cand_pid, shift, shift_start, shift_end):
            for rx, ry in applicable_restriction_intervals(data, policy, cand_pid, shift, shift_start, shift_end):
                if shift_start < rx < shift_end or shift_start < ry < shift_end:
                    return None
        slot_cache = index.setdefault('supervision_slot_info', {})
        slot_key = (shift['id'], tuple(p['id'] for p in kept))
        slot_info = slot_cache.get(slot_key)
        if slot_info is None:
            context, pool_target = supervision_pool_context(data, shift, kept)
            definition = _effective_type_definition_view(context, pool_target)
            sup_rule = definition.get('supervision') or {}
            bounds = {shift_start, shift_end}
            if sup_rule:
                sup_qual = {**context, '_supervision_commitments': {}}
                for p in kept:
                    try:
                        p_intervals = presence_intervals(p)
                    except ValueError:
                        p_intervals = []
                    if any(qualified_supervisor(sup_qual, pool_target, p, lo, hi, definition=definition)
                           for x, y in p_intervals for lo, hi in authority_intervals(context, x, y)):
                        for other, lo, hi in context['_supervision_commitments'].get(p['person_id'], ()):
                            if other != shift['id'] and overlaps(shift_start, shift_end, lo, hi):
                                if shift_start < lo < shift_end:
                                    bounds.add(lo)
                                if shift_start < hi < shift_end:
                                    bounds.add(hi)
            kept_overlaps = set()
            for p in kept:
                if isinstance(p.get('override_reason'), str) and len(p['override_reason'].strip()) >= 3:
                    pa, pb = aware(p['start']), aware(p['end'])
                    if any(other != shift['id'] and overlaps(pa, pb, lo, hi)
                           for other, lo, hi in context['_supervision_commitments'].get(p['person_id'], ())):
                        kept_overlaps.add((shift['id'], p['person_id']))
            bounds.update(coverage_boundaries(context, pool_target, shift_start, shift_end,
                                              inputs=context.get('_trial_boundary_inputs')))
            bounds = sorted(t for t in bounds if shift_start <= t <= shift_end)
            subintervals = []
            for a, b in zip(bounds, bounds[1:]):
                kept_avail = rule_coverage_people(context, pool_target, a, b, definition=definition,
                                                  overlap_pairs=kept_overlaps)
                kept_trainees = [p for p in kept_avail if is_trainee(context, sup_rule, p, a, b)]
                kept_sups = {p['person_id'] for p in kept_avail
                             if qualified_supervisor(context, pool_target, p, a, b, definition=definition)}
                paired_by_sup = defaultdict(list)
                for t in kept_trainees:
                    pair = t.get('supervisor_person_id')
                    if pair in kept_sups:
                        paired_by_sup[pair].append(t)
                cap_plus_one = trainee_cap(sup_rule['trainees_per_supervisor'], len(kept_trainees) + 1)
                base_full = {spid for spid in kept_sups if len(paired_by_sup[spid]) + 1 > cap_plus_one}
                limits_by_sup = {}
                for spid in kept_sups:
                    lims = [pol for pol in supervision_limit_policies(context, pool_target, spid, a, b,
                                                                      policies=data['_counted_policies'])
                            if pol['definition'].get('severity', 'mandatory') == 'mandatory']
                    if lims:
                        limits_by_sup[spid] = [
                            (pol,
                             supervision_capacity(context, pol['definition']['rule'], paired_by_sup[spid], a, b,
                                                  supervisor_id=spid)[0]
                             if pol['definition']['rule']['mode'] != 'allowed_ranks' else None)
                            for pol in lims
                        ]
                subintervals.append((a, b, kept_sups, paired_by_sup, base_full, limits_by_sup))
            slot_info = (context, pool_target, definition, sup_rule, subintervals)
            slot_cache[slot_key] = slot_info
        context, pool_target, definition, sup_rule, subintervals = slot_info
        active_subs = []
        for sub in subintervals:
            a, b = sub[0], sub[1]
            if (coverage_eligible(context, pool_target, definition, cand_pid, a, b)
                    and is_trainee(context, sup_rule, candidate, a, b)):
                required = [q for q, strength in attached_to(context, cand_pid, pool_target, a, b).items()
                            if strength == 'required' and q in sub[2]]
                active_subs.append((sub, required))
        fast_choices = []
        for spid in ordered_supervisors:
            rejected = False
            for (a, b, _kept_sups, paired_by_sup, base_full, limits_by_sup), required in active_subs:
                if spid in base_full or (required and spid not in required):
                    rejected = True
                    break
                if spid in limits_by_sup:
                    for pol, old_detail in limits_by_sup[spid]:
                        rule = pol['definition']['rule']
                        if rule['mode'] == 'allowed_ranks':
                            scope_data = safety_scope_inputs(context, rule)
                            if not set(rule['trainee_category_ids']).intersection(
                                    categories_for(scope_data, cand_pid, a, b)):
                                rejected = True
                                break
                        else:
                            new_detail, _ = supervision_capacity(
                                context, rule, [*paired_by_sup[spid], candidate], a, b, supervisor_id=spid)
                            new_excess = new_detail['scheduled'] - new_detail.get('permitted_maximum', new_detail['maximum'])
                            old_excess = old_detail['scheduled'] - old_detail.get('permitted_maximum', old_detail['maximum'])
                            if new_excess > 0 and (
                                    old_excess <= 0
                                    or new_detail['scheduled'] > old_detail['scheduled']
                                    or new_detail.get('permitted_maximum') != old_detail.get('permitted_maximum')):
                                rejected = True
                                break
                    if rejected:
                        break
            if not rejected:
                if require_proposal and selected is None and len(fast_choices) == 1:
                    # Two valid choices already make the proposal ambiguous in best mode; stop early without validation.
                    fast_choices.append({'supervisor_person_id': spid, 'display_name': data['people'][spid]['display_name'],
                                         'proposal': None})
                    break
                fast_choices.append({
                    'supervisor_person_id': spid,
                    'display_name': data['people'][spid]['display_name'],
                    'proposal': None if (require_proposal and selected is None) else proposal({**candidate, 'supervisor_person_id': spid}),
                })
        if require_proposal and selected is None and len(fast_choices) == 1 and fast_choices[0]['proposal'] is None:
            spid = fast_choices[0]['supervisor_person_id']
            fast_choices[0]['proposal'] = proposal({**candidate, 'supervisor_person_id': spid})
        return fast_choices

    def trial(participant, *, pairing_only=False):
        target = dict(shift, participants=kept + [participant])
        commitments = _trial_supervision_commitments(data, shift, kept + [participant])
        if pairing_only:
            # Alternate associations need session capacity and this trainee's named-supervisor rules, not
            # department-wide fairness/shapes. The selected placement still receives one complete check.
            pairing_shifts = (_ordered_shifts(near_ids | candidate_own | kept_own, target)
                              if shift['id'] in by_id else
                              [target if row['id'] == shift['id'] else row for row in data['shifts']])
            proposed = {**data, 'shifts': pairing_shifts,
                        '_supervision_commitments': commitments, '_reuse_supervision_commitments': True,
                        '_partial': {'shifts': {shift['id']}, 'people': {cand_pid},
                                     'setup_cache': setup_cache},
                        'quota_subjects': ()}
            checked = evaluate(proposed, explain_findings=False, trial_cache=trial_cache)
            return {'findings': [*checked['session_findings'], *checked['person_findings']]}
        proposed = {**data, 'shifts': [target if row['id'] == shift['id'] else row for row in data['shifts']],
                    '_supervision_commitments': commitments, '_reuse_supervision_commitments': True}
        if quota_scope is not None:
            proposed.update(quota_scope)
        return evaluate(proposed, session_cache=cache, explain_findings=False, trial_cache=trial_cache)

    def proposal(participant):
        return s.ParticipantInput.model_validate({key: participant[key] for key in s.ParticipantInput.model_fields
                                                 if key in participant}).model_dump(mode='json')

    choices = []
    if not retain:
        # Same attendance, eligibility, restrictions, grant and independent-commitment helpers as validation.
        pool = index.setdefault('supervision_pool', {})
        key = shift['id'], tuple(p['id'] for p in kept), tuple(intervals)
        if key not in pool:
            context, target = supervision_pool_context(data, shift, kept)
            pool[key] = set.intersection(*({p['person_id'] for p in rule_coverage_people(context, target, a, b)
                if qualified_supervisor(context, target, p, a, b)} for a, b in intervals))
        supervisors = pool[key] - {cand_pid}
        from packages.domain.supervision_levelling import levelled_order, session_spread_policies
        balanced = any(session_spread_policies(
            data['policies'],
            lambda policy, member, duty, lo, hi: policy_applies(data, policy, member, duty, lo, hi),
            cand_pid, shift, lo, hi)
                       for lo, hi in intervals)
        ordered = levelled_order(supervisors, [p.get('supervisor_person_id') for p in kept]) if balanced else sorted(
            supervisors, key=lambda pid: (data['people'][pid]['display_name'].casefold(), pid))
        if require_proposal and len(ordered) == 1:
            # Best mode needs only the complete trial below for the sole possible pairing; blocked rows are discarded.
            pid = ordered[0]
            choices.append({'supervisor_person_id': pid, 'display_name': data['people'][pid]['display_name'],
                            'proposal': proposal({**candidate, 'supervisor_person_id': pid})})
            ordered = []
        if ordered:
            fast_choices = _fast_pairing_choices(ordered)
            if fast_choices is not None:
                choices.extend(fast_choices)
            else:
                unpaired = trial(candidate, pairing_only=True)
                for pid in ordered:
                    named = {**candidate, 'supervisor_person_id': pid}
                    result = trial(named, pairing_only=True)
                    # Capacity findings belong to the supervisor; whole-roster comparison must see them too.
                    if compare_findings(unpaired, result, protect_intervals=True)['new_or_worse_findings'] or any(
                            f['code'] in {'SUPERVISION_PAIRING', 'ATTACHMENT_PAIRING'}
                            and f.get('person_id') == cand_pid and f.get('shift_id') == shift['id']
                            for f in finding_observations(result)):
                        continue
                    choices.append({'supervisor_person_id': pid, 'display_name': data['people'][pid]['display_name'],
                                    'proposal': proposal(named)})
    chosen = (next((c for c in choices if c['supervisor_person_id'] == selected), None) if selected
              else choices[0] if len(choices) == 1 else None)
    if choices_only:
        return {**info, 'supervision': {'choices': choices, 'choice_required': not retain and not selected and len(choices) > 1,
                'proposal': proposal(candidate) if retain else chosen['proposal'] if chosen else None}}
    if require_proposal and not retain and chosen is None:
        # Best-first never selects an unpaired/ambiguous proposal. It needs no whole-rota verdict for that refusal.
        return {**info, 'supervision': {'proposal': None}}

    def split_quotas(check):
        quota_rows, other_rows = [], []
        for row in finding_observations(check):
            (quota_rows if _quota_finding(row) else other_rows).append(row)
        return ({**check, 'findings': quota_rows, '_plain_findings': True},
                {**check, 'findings': other_rows, '_plain_findings': True})

    if can_partial:
        # Fast single-pass partial trial: checks only this shift's session rules + this trainee's complete own duties.
        has_resources = bool(index.get('has_resources'))
        near_comm_cache = index.setdefault('near_supervision_commitments', {})
        near_comm_key = (shift['id'], tuple(p['id'] for p in shift['participants']))
        if near_comm_key not in near_comm_cache:
            near_comm = defaultdict(list)
            for sid in near_ids:
                row = by_id.get(sid)
                if row is None:
                    continue
                parts = shift['participants'] if sid == shift['id'] else row['participants']
                for p in parts:
                    near_comm[p['person_id']].append((sid, aware(p['start']), aware(p['end'])))
            near_comm_cache[near_comm_key] = dict(near_comm)
        near_commitments_base = {'_supervision_commitments': near_comm_cache[near_comm_key]}

        partial_bases = index.setdefault('supervision_partial_baselines', {})
        base_key = (shift['id'], tuple(p['id'] for p in shift['participants']))
        if base_key not in partial_bases:
            orig_target = dict(shift, participants=[dict(row) for row in shift['participants']])
            base_shifts = _ordered_shifts(near_ids, orig_target)
            base_people = frozenset(p['person_id'] for row in base_shifts for p in row['participants'])
            base_view = _filtered_view(data, base_shifts, (), (),
                                       trial_people=base_people, include_kept_restrictions=True)
            base_focus = [shift['id']]
            base_checked = evaluate({
                **base_view, 'shifts': base_shifts, 'focus_ids': base_focus, 'quota_subjects': (),
                '_skip_staffing_quota': True,
                '_supervision_commitments': near_comm_cache[near_comm_key],
                '_reuse_supervision_commitments': True,
                '_staffing_baseline': 'supervision_baseline',
                '_partial': {'shifts': {shift['id']}, 'people': set(), 'setup_cache': setup_cache,
                             'include_resources': has_resources,
                             'mandatory_order_groups': (frozenset(base_focus), frozenset(s['id'] for s in base_shifts), ())},
            }, explain_findings=False, trial_cache=trial_cache)
            partial_bases[base_key] = (
                [row for row in finding_observations({'findings': base_checked['session_findings']})
                 if not _quota_finding(row)],
                [row for row in finding_observations({'findings': base_checked['person_findings']})
                 if row.get('person_id') is None and not _quota_finding(row)],
                base_people,
            )
        base_session_findings, base_resource_findings, base_people = partial_bases[base_key]

        def _kept_shift_errors():
            kept_err_cache = index.setdefault('kept_shift_errors', {})
            kept_key = (shift['id'], tuple(p['id'] for p in kept))
            if kept_key not in kept_err_cache:
                kept_pids = {p['person_id'] for p in kept}
                stored_shift_errs = (index.get('stored_shift_person_errors')
                                     if evaluate is _DEFAULT_EVALUATE else None)
                if (stored_shift_errs is not None and replaced is None
                        and (ws_focus is None or shift['id'] in ws_focus)):
                    kept_err_cache[kept_key] = [f for f in stored_shift_errs.get(shift['id'], ())
                                                if f.get('person_id') in kept_pids]
                elif kept_pids:
                    kept_duty_ids = set(near_ids)
                    for kpid in kept_pids:
                        kept_duty_ids.update(d[0]['id'] for d in duties.get(kpid, ()))
                    kept_shifts = _ordered_shifts(kept_duty_ids, dict(shift, participants=kept))
                    kept_focus = [s['id'] for s in kept_shifts if ws_focus is None or s['id'] in ws_focus]
                    kept_view = _filtered_view(data, kept_shifts, kept_pids, (), trial_people=kept_pids)
                    kept_checked = evaluate({
                        **kept_view, 'shifts': kept_shifts, 'focus_ids': kept_focus,
                        'person_rule_subjects': kept_pids, 'quota_subjects': (),
                        '_skip_staffing_quota': True, '_reuse_supervision_commitments': True,
                        '_partial': {'shifts': set(), 'people': kept_pids, 'setup_cache': setup_cache},
                    }, explain_findings=False, trial_cache=trial_cache)
                    kept_err_cache[kept_key] = [
                        f for f in finding_observations({'findings': kept_checked['person_findings']})
                        if f['severity'] == 'error' and f.get('shift_id') == shift['id'] and f.get('person_id') in kept_pids
                    ]
                else:
                    kept_err_cache[kept_key] = []
            return kept_err_cache[kept_key]

        ws_focus = index.get('workspace_focus_set')

        chosen_participant = candidate if retain or chosen is None else {
            **candidate, 'supervisor_person_id': chosen['supervisor_person_id']}
        # Keep every own duty of the trainee so focal[0] citations, day/weekend runs and duty runs match full-rota checks.
        cand_focus = [d[0]['id'] for d in candidate_mine if ws_focus is None or d[0]['id'] in ws_focus]
        target = dict(shift, participants=kept + [chosen_participant])
        trial_shifts = _ordered_shifts(near_ids | candidate_own, target)
        trial_focus = [shift['id'], *cand_focus]
        commitments = _trial_supervision_commitments(near_commitments_base, shift, target['participants'])
        near_people = (frozenset(p['person_id'] for sid in near_ids if sid in by_id
                                 for p in (kept if sid == shift['id'] else by_id[sid]['participants']))
                       | {cand_pid})
        trial_view = _filtered_view(data, trial_shifts, {cand_pid}, (),
                                    trial_people=near_people, include_kept_restrictions=True)
        eval_payload = {
            **trial_view, 'shifts': trial_shifts, 'focus_ids': trial_focus,
            'person_rule_subjects': {cand_pid}, 'quota_subjects': (), '_skip_staffing_quota': True,
            '_supervision_commitments': commitments, '_reuse_supervision_commitments': True,
            '_partial': {'shifts': {shift['id']}, 'people': {cand_pid}, 'setup_cache': setup_cache,
                         'include_resources': has_resources,
                         'mandatory_order_groups': (frozenset(trial_focus), frozenset(s['id'] for s in trial_shifts), ())},
        }
        checked = evaluate(eval_payload, explain_findings=False, trial_cache=trial_cache)
        cand_person_findings = [f for f in checked['person_findings'] if f.get('person_id') == cand_pid]
        resource_findings = [f for f in checked['person_findings'] if f.get('person_id') is None]
        rot_leave_by_pid = index.get('rotation_leave_findings_by_person')
        if rot_leave_by_pid:
            extra_rot_leave = [f for rpid in (near_people - base_people) for f in rot_leave_by_pid.get(rpid, ())]
        else:
            extra_rot_leave = ()
        session_base_rows = [*base_session_findings, *extra_rot_leave] if extra_rot_leave else base_session_findings
        session_changes = compare_findings(
            {'findings': session_base_rows, '_plain_findings': True},
            {'findings': checked['session_findings']},
            severities=('error', 'warning'),
        )['new_or_worse_findings']
        resource_changes = (compare_findings(
            {'findings': base_resource_findings, '_plain_findings': True},
            {'findings': resource_findings},
            severities=('error', 'warning'),
        )['new_or_worse_findings'] if resource_findings else [])
        if not cand_person_findings:
            person_changes = []
        elif not candidate_mine:
            person_changes = [f for f in finding_observations({'findings': cand_person_findings})
                              if f.get('severity') in {'error', 'warning'}]
        else:
            def _partial_sup_person_base():
                p_cache = index.setdefault('partial_sup_person_baselines', {})
                p_key = (cand_pid, tuple(d[0]['id'] for d in candidate_mine))
                if p_key not in p_cache:
                    own_shifts = _ordered_shifts(candidate_own)
                    own_focus = [s['id'] for s in own_shifts if ws_focus is None or s['id'] in ws_focus]
                    p_view = _filtered_view(data, own_shifts, {cand_pid}, (), trial_people={cand_pid})
                    p_checked = evaluate({
                        **p_view, 'shifts': own_shifts, 'focus_ids': own_focus,
                        'person_rule_subjects': {cand_pid}, 'quota_subjects': (),
                        '_skip_staffing_quota': True, '_reuse_supervision_commitments': True,
                        '_staffing_baseline': 'person_baseline',
                        '_partial': {'shifts': set(), 'people': {cand_pid}, 'setup_cache': setup_cache},
                    }, explain_findings=False, trial_cache=trial_cache) if own_shifts else {'person_findings': []}
                    p_cache[p_key] = [f for f in finding_observations({'findings': p_checked['person_findings']})
                                      if f.get('person_id') == cand_pid]
                return p_cache[p_key]

            stored_by_person = (index.get('stored_findings_by_person')
                                if evaluate is _DEFAULT_EVALUATE else None)
            if (stored_by_person is not None and replaced is None
                    and ws_focus is not None and all(d[0]['id'] in ws_focus for d in candidate_mine)):
                person_base_rows = stored_by_person.get(cand_pid, ())
                person_changes = compare_findings(
                    {'findings': list(person_base_rows), '_plain_findings': True},
                    {'findings': cand_person_findings},
                    severities=('error', 'warning'),
                )['new_or_worse_findings']
                if person_changes:
                    person_changes = compare_findings(
                        {'findings': list(_partial_sup_person_base()), '_plain_findings': True},
                        {'findings': cand_person_findings},
                        severities=('error', 'warning'),
                    )['new_or_worse_findings']
            else:
                person_changes = compare_findings(
                    {'findings': list(_partial_sup_person_base()), '_plain_findings': True},
                    {'findings': cand_person_findings},
                    severities=('error', 'warning'),
                )['new_or_worse_findings']
        time_overlaps = [f for f in person_changes if f.get('code') == 'TIME_OVERLAP']
        other_person_changes = [f for f in person_changes if f.get('code') != 'TIME_OVERLAP']
        changes = [*time_overlaps, *session_changes, *other_person_changes, *resource_changes]
        if (defer_warn_quota and not any(f['severity'] == 'error' for f in changes)
                and any(f['severity'] == 'warning' for f in changes)):
            return {**info, 'status': 'warn', 'fills': False, 'findings': [],
                    'supervision': {'proposal': chosen['proposal'], 'supervisor_person_id': chosen['supervisor_person_id'],
                                    'supervisor_name': chosen['display_name'], 'choices': choices},
                    '_deferred_warn': True}
        if not (require_proposal and any(f['severity'] == 'error' for f in changes)):
            quota_count = 0
            if index['fast']['_quota_policies'] and (q_checked_pair := quota_source_fn(cand_pid, target)) is not None:
                q_source = q_checked_pair
                q_checked = evaluate({**data, **quota_scope, **q_source, '_reuse_supervision_commitments': True},
                                     quota_only=True, quota_goals=True, explain_findings=False, trial_cache=trial_cache)
                trial_quota, _ = split_quotas(q_checked)
                base_quota, _ = split_quotas(check_quota_baseline(quota_scope['quota_subjects']))
                quota_changes = _with_unresolved_quotas(_new_candidate_findings(base_quota, trial_quota),
                                                        trial_quota, base_quota)
                quota_count = len(quota_changes)
                changes = [*quota_changes, *changes]
            if replaced and outgoing_changes_fn is not None and (removed := outgoing_changes_fn()):
                if other_person_changes:
                    # Both candidate and outgoing have personal findings: run one combined 2-person partial check
                    # so policy-major / commitments-minor finding order matches full-rota evaluate() identically.
                    out_own = {d[0]['id'] for opid in outgoing_ids for d in duties.get(opid, ())}
                    comb_ids = near_ids | candidate_own | out_own
                    comb_people = {cand_pid} | outgoing_ids
                    orig_shift = dict(shift, participants=[dict(row) for row in shift['participants']])
                    comb_before_shifts = _ordered_shifts(comb_ids, orig_shift)
                    comb_after_shifts = _ordered_shifts(comb_ids, target)
                    comb_focus = [s['id'] for s in comb_before_shifts if ws_focus is None or s['id'] in ws_focus]
                    comb_view = _filtered_view(data, comb_before_shifts, comb_people, (), trial_people=comb_people)
                    comb_common = {
                        **comb_view, 'focus_ids': comb_focus,
                        'person_rule_subjects': comb_people, 'quota_subjects': (),
                        '_skip_staffing_quota': True, '_reuse_supervision_commitments': True,
                        '_partial': {'shifts': set(), 'people': comb_people, 'setup_cache': setup_cache},
                    }
                    comb_before = evaluate({**comb_common, **_isolate_snapshot_caches(comb_common), 'shifts': comb_before_shifts},
                                           explain_findings=False, trial_cache=trial_cache)
                    comb_after = evaluate({**comb_common, **_isolate_snapshot_caches(comb_common), 'shifts': comb_after_shifts},
                                          explain_findings=False, trial_cache=trial_cache)
                    comb_person_changes = compare_findings(
                        {'findings': [f for f in comb_before['person_findings'] if f.get('person_id') in comb_people]},
                        {'findings': [f for f in comb_after['person_findings'] if f.get('person_id') in comb_people]},
                        severities=('error', 'warning'),
                    )['new_or_worse_findings']
                    comb_overlaps = [f for f in comb_person_changes if f.get('code') == 'TIME_OVERLAP']
                    comb_other = [f for f in comb_person_changes if f.get('code') != 'TIME_OVERLAP']
                    base_prefix = changes[:len(changes) - len(other_person_changes)]
                    if comb_overlaps:
                        seen_ov = {(_candidate_finding_key(f), f['severity']) for f in base_prefix}
                        extra_ov = [f for f in comb_overlaps if (_candidate_finding_key(f), f['severity']) not in seen_ov]
                        if extra_ov:
                            ov_pos = quota_count + len(time_overlaps)
                            base_prefix = [*base_prefix[:ov_pos], *extra_ov, *base_prefix[ov_pos:]]
                    changes = [*base_prefix, *comb_other]
                else:
                    seen_keys = {(_candidate_finding_key(f), f['severity']) for f in changes}
                    out_overlaps = [f for f in removed if f.get('code') == 'TIME_OVERLAP'
                                    and (_candidate_finding_key(f), f['severity']) not in seen_keys]
                    out_other = [f for f in removed if f.get('code') != 'TIME_OVERLAP'
                                 and (_candidate_finding_key(f), f['severity']) not in seen_keys]
                    if out_overlaps:
                        ov_pos = quota_count + len(time_overlaps)
                        changes = [*changes[:ov_pos], *out_overlaps, *changes[ov_pos:]]
                    changes.extend(out_other)
        result_findings = [*checked['session_findings'], *cand_person_findings, *resource_findings]
        remaining = [f for f in finding_observations({'findings': result_findings})
                     if f['severity'] == 'error' and f.get('shift_id') == shift['id']]
        if not any(f['severity'] == 'error' for f in changes) and not (not retain and not selected and len(choices) > 1):
            if kept_errs := _kept_shift_errors():
                remaining.extend(kept_errs)
        result = {'findings': result_findings, 'coverage': checked['coverage']}
    else:
        if 'supervision_baseline' not in index:
            # Reuse fresh workspace validation when available; otherwise compute once per rota.
            reusable = data.get('_reusable_validation') if evaluate is _DEFAULT_EVALUATE else None
            if reusable is not None:
                baseline = reusable
            else:
                baseline_data = {**data, 'quota_subjects': ()} if quota_scope is not None else data
                baseline = evaluate({**baseline_data, '_staffing_baseline': 'supervision_baseline'},
                                    session_cache=cache, explain_findings=False, trial_cache=trial_cache)
            if quota_scope is not None:
                baseline = {**baseline, 'findings': [row for row in finding_observations(baseline) if not _quota_finding(row)],
                            '_plain_findings': True}
            index['supervision_baseline'] = baseline
        baseline = index['supervision_baseline']
        result = trial(candidate if retain or chosen is None else {**candidate, 'supervisor_person_id': chosen['supervisor_person_id']})
        if quota_scope is None:
            base_quota, baseline = split_quotas(baseline)
        elif result.get('quota_report') is None and not data.get('_skip_staffing_quota'):
            # Both sides use the same expanded catalogue and dates. Truncation always produces an incomplete report.
            base_quota = {'findings': []}
        else:
            base_quota, _ = split_quotas(check_quota_baseline(quota_scope['quota_subjects']))
        trial_quota, non_quota = split_quotas(result)
        changes = _with_unresolved_quotas(_new_candidate_findings(base_quota, trial_quota), trial_quota, base_quota)
        changes += compare_findings(baseline, non_quota, severities=('error', 'warning'))['new_or_worse_findings']
        remaining = [f for f in finding_observations(result)
                     if f['severity'] == 'error' and f.get('shift_id') == shift['id']]

    errors = [f for f in changes if f['severity'] == 'error']
    warnings = [f for f in changes if f['severity'] == 'warning']
    required = not retain and not selected and len(choices) > 1
    if required:
        # Without a choice the offered trial remains unpaired; this is an explicit decision, not a rule waiver.
        errors = [f for f in errors if not (f['code'] in {'SUPERVISION_PAIRING', 'ATTACHMENT_PAIRING'}
                  and f.get('person_id') == cand_pid and f.get('shift_id') == shift['id'])]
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


_DEFAULT_SUPERVISION_PLAN = supervision_plan


def check_people(source, shift, replaced, candidates, best=False, index=None, *, retain_assignment=False, finding=None,
                 supervisor_person_id=None, include_reason_short=False, session_safety=True, prohibits_override=None,
                 progress=None, cancelled=None):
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
    `finding`: a server-validated current session issue; resolves is unknown unless the existing covered trial
    checks all its constraints. Only session-local minimum cover is supported for additions, not replacements."""
    from datetime import timedelta
    from zoneinfo import ZoneInfo
    from packages.domain.time import aware
    from packages.domain.validation import (qualification_failures, is_trainee, PERSON_ROWS,
        rotation_blocks, available_for_coverage, blocking_restrictions, policy_applies,
        workload_selected, workload_gaps, workload_weekend_violations, participation_start_day, exception_for,
        effective_type_definition, NOT_PERSON_RULES, remediation_type_for, trainee_intervals,
        rule_coverage_people, qualified_supervisor, pairing_obligations)
    from packages.domain.date_sets import prepare_date_sets
    from packages.domain.validation import supervision_commitments
    if index is None:
        index = people_index(source)
        # All trials for this session keep reservation times and planned presence, including across pairings.
        index['fast']['_assignment_presence_cache'] = {}
    live, times, duties, rows_of = index['live'], index['times'], index['duties'], index['rows_of']
    by_id = index.get('by_id') or {row['id']: row for row in live}
    order_of = index['order']
    kept = [p for p in shift['participants'] if not replaced or p['id'] != replaced['id']]
    slot = fill_slot(shift, replaced)
    start, end = aware(shift['start']), aware(shift['end'])
    eff_defs = index.setdefault('effective_definitions', {})
    definition = eff_defs.get(shift['id'])
    if definition is None:
        definition = effective_type_definition(source, shift)
        eff_defs[shift['id']] = definition
    shift_has_lead = bool(definition.get('lead') or index.get('has_lead_rules'))
    if shift_has_lead:
        lead_data = dict(index['fast'])
        leadership.prepare(lead_data)
        lead_duty = {**shift, 'participants': kept}
        lead_boundaries = leadership.lead_order_boundaries(lead_data, lead_duty)
    else:
        lead_data = lead_duty = lead_boundaries = None
    # Shared cover and capacity only involve sessions overlapping this one; the candidate's own rules use their own duties.
    near_cache = index.setdefault('near_cache', {})
    near = near_cache.get(shift['id'])
    if near is None:
        near = frozenset(row['id'] for row in live if times[row['id']][0] < end and start < times[row['id']][1])
        near_cache[shift['id']] = near
    zone = index.get('zone') or ZoneInfo(source['organisation']['timezone'])
    local = start.astimezone(zone)
    week_lo = (local - timedelta(days=(local.weekday() - source['organisation'].get('week_start', 0)) % 7)).replace(hour=0, minute=0, second=0, microsecond=0)
    week_hi = week_lo + timedelta(days=7)
    services = source.get('services') or {}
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
    session_caches = index.setdefault('replacement_session_caches', {})
    setup_cache = index.setdefault('supervision_setup_cache', {})

    def session_cache_for(policies):
        key = tuple(id(policy) for policy in policies)
        return session_caches.setdefault(key, {})
    baseline = None
    outgoing = {replaced['person_id']} if replaced else set()
    removal_findings = {}
    outgoing_eval = None

    def outgoing_changes(*, canonical_compare=False):
        """The removed seat changes the outgoing person's rule checks once for every ordinary candidate."""
        nonlocal outgoing_eval
        if canonical_compare not in removal_findings:
            found = []
            own = {row['id']: row for pid in outgoing for row, _, _, _ in duties.get(pid, ())}
            if len(own) > 1 and any(p['definition']['rule']['kind'] not in NOT_PERSON_RULES
                                     for p in index['fast']['_counted_policies']):
                if outgoing_eval is None:
                    # Keep all their institutional duties and the original rota focus. The exact edit uses the same
                    # person checks. The ordinary trial still checks changes to cover, quotas and other participants.
                    before = list(own.values())
                    after = [dict(row, participants=kept) if row['id'] == shift['id'] else row for row in before]
                    out_pid = next(iter(outgoing)) if len(outgoing) == 1 else None
                    out_view = (_build_filtered_trial_view(before, out_pid, include_kept_policies=False,
                                                           trial_people={out_pid})
                                if out_pid is not None else index['fast'])
                    data = {**out_view, '_partial': {'shifts': set(), 'people': outgoing, 'setup_cache': setup_cache},
                            'person_rule_subjects': outgoing,
                            'quota_subjects': (), '_reuse_supervision_commitments': True}

                    def person_findings(shifts):
                        checked = evaluate({**data, **_isolate_snapshot_caches(data), 'shifts': shifts},
                                           explain_findings=False, trial_cache=trial_cache)
                        return {'findings': [f for f in checked['person_findings'] if f.get('person_id') in outgoing]}

                    after_res = person_findings(after)
                    before_res = person_findings(before) if after_res['findings'] else {'findings': []}
                    outgoing_eval = (before_res, after_res)
                before_res, after_res = outgoing_eval
                if not after_res['findings']:
                    found = []
                elif canonical_compare:
                    from packages.domain.feasibility import compare_findings
                    found = compare_findings(before_res, after_res,
                                             severities=('error', 'warning'))['new_or_worse_findings']
                else:
                    found = _new_candidate_findings(before_res, after_res)
            removal_findings[canonical_compare] = found
        return removal_findings[canonical_compare]

    quota_subjects = frozenset(named) | outgoing
    quota_dates = quota_lo, quota_hi
    quota_cache = index.setdefault('replacement_quota_cache', {})
    quota_baseline = None
    quota_facts = {name: index['fast'][name] for name in PERSON_ROWS if name in source}
    quota_facts.update(_person_rows=index['fast']['_person_rows'], _quota_cache=quota_cache)
    quota_limit_exceeded = bool((source.get('quota_context') or {}).get('limit_exceeded'))
    matching_quota_list = [
        p for p in index['fast']['_quota_policies']
        if p['definition']['rule']['starts_on'] <= quota_hi and quota_lo < p['definition']['rule']['ends_on']
    ]
    matching_quota_policies = tuple(id(p) for p in matching_quota_list)
    has_exclude_fixed_schedule_quota = bool(index.get('has_exclude_fixed_schedule_quota'))

    def _ensure_quota_facts():
        if '_date_set_cache' not in quota_facts:
            all_shifts = index['fast']['shifts']
            if '_quota_date_set_cache' not in index:
                index['_quota_date_set_cache'] = prepare_date_sets(index['fast'])
            quota_facts.update(shifts=all_shifts, _date_set_cache=index['_quota_date_set_cache'],
                               _quota_participant_count=sum(len(row['participants']) for row in all_shifts))

    def _baseline_quota_person_shifts(subject):
        own_duties = {row['id']: row for row, _, _, _ in duties.get(subject, ())}
        return (own_duties[sid] for sid in sorted(own_duties, key=order_of.__getitem__))

    def check_quotas(subjects):
        data = {**index['fast'], 'quota_subjects': subjects, 'quota_dates': quota_dates,
                '_quota_cache': quota_cache, '_reuse_supervision_commitments': True,
                '_staffing_baseline': 'quota_baseline'}
        if (not index['balance_goals'] and not index.get('has_absence_closures')
                and not has_exclude_fixed_schedule_quota and index['fast']['_quota_policies']):
            _ensure_quota_facts()
            data.update(_date_set_cache=quota_facts['_date_set_cache'],
                        _quota_person_shifts=_baseline_quota_person_shifts,
                        _quota_participant_count=quota_facts['_quota_participant_count'])
        if index['balance_goals']:
            data.update(_include_staffing_goals=True, person_rule_subjects=subjects)
        return evaluate(data, quota_only=True, quota_goals=True, explain_findings=False, trial_cache=trial_cache)

    def quota_findings(subjects):
        """Share complete observations across candidates in the same window and assignment state."""
        nonlocal quota_baseline
        if (evaluate is _DEFAULT_EVALUATE
                and not matching_quota_policies and not quota_limit_exceeded and not index['balance_goals']):
            return {'findings': [], '_plain_findings': True}
        if (not index['balance_goals'] and not quota_limit_exceeded
                and not has_exclude_fixed_schedule_quota and matching_quota_policies):
            by_set = index.setdefault('replacement_quota_by_policy_set', {})
            entry = by_set.get(matching_quota_policies)
            if entry is None:
                checked = check_quotas(quota_subjects)
                report = checked['quota_report']
                by_person = defaultdict(list)
                for observation in finding_observations(checked):
                    by_person[observation.get('person_id')].append(observation)
                entry = {
                    'complete': report is None or report['complete'],
                    'audience': set(quota_subjects),
                    'by_person': by_person,
                    'dirty': set(),
                }
                by_set[matching_quota_policies] = entry
            if entry['complete']:
                # Refresh dirty people only when a dirty or unseen subject is actually queried;
                # batching all currently dirty audience members ensures at most one refresh per target.
                needed = (entry['dirty'] & set(subjects)) | (set(subjects) - entry['audience'])
                if needed:
                    to_refresh = (entry['dirty'] & entry['audience']) | needed
                    refreshed = check_quotas(frozenset(to_refresh))
                    rep = refreshed['quota_report']
                    if rep is not None and not rep['complete']:
                        entry['complete'] = False
                        return check_quotas(subjects)
                    for pid in to_refresh:
                        entry['by_person'].pop(pid, None)
                    for observation in finding_observations(refreshed):
                        pid = observation.get('person_id')
                        if pid is not None:
                            entry['by_person'][pid].append(observation)
                    entry['audience'].update(to_refresh)
                    entry['dirty'].difference_update(to_refresh)
                by_person = entry['by_person']
                return {'findings': [row for pid in (None, *sorted(subjects)) for row in by_person.get(pid, ())],
                        '_plain_findings': True}
            return check_quotas(subjects)
        if quota_baseline is None:
            if 'replacement_assignment_signature' not in index:
                index['replacement_assignment_signature'] = tuple((row['id'], repr(row['participants'])) for row in live)
            key = quota_subjects, quota_dates, index['replacement_assignment_signature']
            cache = index.setdefault('replacement_quota_baseline', {})
            if key not in cache:
                checked = check_quotas(quota_subjects)
                report = checked['quota_report']
                by_person, standalone = defaultdict(list), []
                for observation in finding_observations(checked):
                    if _standalone_balance_finding(observation):
                        standalone.append(observation)
                    else:
                        by_person[observation.get('person_id')].append(observation)
                cache[key] = report is None or report['complete'], by_person, standalone
            quota_baseline = cache[key]
        complete, by_person, standalone = quota_baseline
        if not complete:
            # A report-wide bound can omit rows that are available for the smaller trial audience.
            return check_quotas(subjects)
        return {'findings': [*standalone, *(row for pid in (None, *sorted(subjects)) for row in by_person.get(pid, ()))],
                '_plain_findings': True}

    def scoped_duties(pid, mine):
        return _scoped_person_duties(index, pid, mine, start, end)

    prepared_session_findings = None

    def with_person_baseline(checked, pid, mine, quota=()):
        """Existing findings on the candidate's other duties are not caused by this placement."""
        nonlocal prepared_session_findings
        if prepared_session_findings is None or prepared_session_findings[0] is not checked:
            prepared_session_findings = checked, {
                (_candidate_finding_key(f), f['severity']): f for f in finding_observations(checked)
                if f['code'] not in {'BALANCE_GOAL', 'BALANCE_PAIR'}}
        stored_by_person = (index.get('stored_findings_by_person')
                            if evaluate is _DEFAULT_EVALUATE else None)
        ws_focus = index.get('workspace_focus_set', ())
        if (stored_by_person is not None and replaced is None
                and all(row['id'] in ws_focus for row, _, _, _ in mine)):
            person_rows = stored_by_person.get(pid, ())
        else:
            cache = index.setdefault('replacement_person_baselines', {})
            key = pid, tuple((row['id'], repr(row['participants'])) for row, _, _, _ in mine)
            if key not in cache:
                own = {row['id']: row for row, _, _, _ in mine}
                data = {**index['fast'], 'shifts': list(own.values()), 'focus_ids': list(own),
                        'person_rule_subjects': {pid}, 'skip_coverage': True, '_skip_staffing_quota': True,
                        '_allow_session_cache_with_skip_coverage': True, '_reuse_supervision_commitments': True}
                data['_supervision_commitments'] = supervision_commitments(data)
                cache[key] = (evaluate({**data, '_staffing_baseline': 'person_baseline'},
                                      explain_findings=False, session_cache=baseline_session_cache, trial_cache=trial_cache)
                              if own else {'findings': []})
            person_rows = finding_observations(cache[key])
        findings = {**prepared_session_findings[1], **{
            (_candidate_finding_key(f), f['severity']): f for f in person_rows
            if f['code'] not in {'BALANCE_GOAL', 'BALANCE_PAIR'}}}
        return {**checked, 'findings': [*findings.values(), *quota]}

    def safety_baseline():
        """One session baseline shared by every candidate, computed once and only when a candidate needs it."""
        nonlocal baseline
        if baseline is None:
            # Keep the replaced seat in the baseline so a lost lead or other session safety
            # fact is visible; candidate trials remain scoped to the candidate's own duties.
            baseline_participants = [dict(row) for row in shift['participants']]
            baseline_ids = (near | {shift['id']}) & by_id.keys()
            baseline_shifts = [dict(by_id[sid], participants=baseline_participants) if sid == shift['id'] else by_id[sid]
                               for sid in sorted(baseline_ids, key=order_of.__getitem__)]
            baseline_data = {**index['fast'], 'shifts': baseline_shifts, 'focus_ids': sorted(baseline_ids),
                             '_skip_staffing_quota': True,
                             '_staffing_selection_source': index['fast'],
                             '_supervision_commitments': supervision_commitments(
                                 {**index['fast'], 'shifts': baseline_shifts}),
                             '_reuse_supervision_commitments': True}
            # The private marker is test-only instrumentation; validation ignores unknown snapshot keys.
            baseline = evaluate({**baseline_data, '_staffing_baseline': 'baseline',
                                 'focus_ids': [shift['id']], 'skip_coverage': False},
                                explain_findings=False, trial_cache=trial_cache)
        return baseline

    session_people = (frozenset(p['person_id'] for sid in near if sid in by_id for p in by_id[sid]['participants'])
                      | {p['person_id'] for p in kept})

    def _build_filtered_trial_view(keep_shifts, pid, *, include_kept_policies=False, trial_people=None):
        return _build_reduced_view(index, index['fast'], keep_shifts,
                                   ({pid} if pid is not None else ()),
                                   include_kept_policies=include_kept_policies,
                                   trial_people=trial_people, outgoing_ids=outgoing)

    partial_session_base = None

    def partial_session_baseline():
        """Shift-once partial session baseline shared by every non-trainee candidate."""
        nonlocal partial_session_base
        if partial_session_base is None:
            cache = index.setdefault('partial_session_baselines', {})
            bkey = (shift['id'], tuple(p['id'] for p in shift['participants']))
            if bkey not in cache:
                baseline_participants = [dict(row) for row in shift['participants']]
                baseline_ids = (near | {shift['id']}) & by_id.keys()
                baseline_shifts = [dict(by_id[sid], participants=baseline_participants) if sid == shift['id'] else by_id[sid]
                                   for sid in sorted(baseline_ids, key=order_of.__getitem__)]
                base_people = frozenset(p['person_id'] for row in baseline_shifts for p in row['participants'])
                base_view = _build_filtered_trial_view(baseline_shifts, None, include_kept_policies=True,
                                                       trial_people=base_people)
                base_focus = [shift['id']]
                checked = evaluate({
                    **base_view, 'shifts': baseline_shifts, 'focus_ids': base_focus,
                    'quota_subjects': (), '_skip_staffing_quota': True,
                    'skip_coverage': False,
                    '_supervision_commitments': supervision_commitments({**index['fast'], 'shifts': baseline_shifts}),
                    '_reuse_supervision_commitments': True,
                    '_staffing_baseline': 'baseline',
                    '_partial': {'shifts': {shift['id']}, 'people': set(), 'setup_cache': setup_cache,
                                 'include_resources': bool(index.get('has_resources')),
                                 'mandatory_order_groups': (frozenset(base_focus), frozenset(s['id'] for s in baseline_shifts), ())},
                }, explain_findings=False, trial_cache=trial_cache)
                cache[bkey] = (
                    list(finding_observations({'findings': checked['session_findings']})),
                    [f for f in finding_observations({'findings': checked['person_findings']})
                     if f.get('person_id') is None],
                    base_people,
                )
            partial_session_base = cache[bkey]
        return partial_session_base

    # shortcut: retain the full trial when counting rules are active so their independent finding is preserved; remove
    # this fallback when a shared cheap counting precheck exists.
    counting_policies_present = index['counting_policies_present']
    shift_type_id = shift['assignment_type_id']

    def _prep_safety_policies(items):
        prepared = []
        for pos, policy in items:
            rule = policy['definition']['rule']
            kind = rule['kind']
            if kind == 'min_rest':
                prepared.append((pos, policy, kind, timedelta(hours=rule['hours']), None, None))
            elif kind == 'travel_buffer':
                prepared.append((pos, policy, kind, timedelta(hours=rule['minutes'] / 60), None, None))
            else:
                from_ids = frozenset(rule.get('from_type_ids', ()))
                to_ids = frozenset(rule.get('to_type_ids', ()))
                if shift_type_id in from_ids or shift_type_id in to_ids:
                    prepared.append((pos, policy, kind, None, from_ids, to_ids))
        return prepared

    shift_safety_shared = _prep_safety_policies(index['safety_shared_policies'])
    safety_personal_by_person = index['safety_personal_by_person']
    external_commitment_people = index.get('external_commitment_people', ())
    from packages.domain.weekends import presence_weekends
    org_zone_name = index['zone_name']
    weekend_shift_cache = index.setdefault('weekend_shift_cache', {})
    weekend_policies = [policy for policy in index['mandatory_weekend_policies']
                        if presence_weekends([(start, end)], org_zone_name, policy['definition']['rule'])] if best else []
    supervision_cfg = definition.get('supervision') or {}
    trainee_category_ids = frozenset(supervision_cfg.get('trainee_category_ids') or ())
    person_category_ids = index['person_category_ids']
    # Session-level safety is strict by default. Person score and Why pass an explicit
    # false value only because their complete placement trials re-add those findings
    # before scoring or presenting the final opportunity.
    strict_session_safety = session_safety
    other_near = near - {shift['id']}
    outgoing_in_other_near = bool(outgoing and other_near and any(
        d[0]['id'] in other_near for opid in outgoing for d in duties.get(opid, ())
    ))
    can_partial_plain_base = (
        len(by_id) > 2
        and bool(index.get('all_rules_partial_safe'))
        and finding is None
        and shift['id'] in by_id
        and not outgoing_in_other_near
        and not quota_limit_exceeded
    )

    def cheap_exclusion(pid, mine, qualification=None):
        """Return an early blocker before a candidate reaches the full validator trial."""
        failures = qualification if qualification is not None else qualification_failures(
            index['fast'], pid, shift, definition, start, end)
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
        candidate = None
        entries = None
        zone = source['organisation']['timezone']
        if best or not counting_policies_present:
            extra_safety = safety_personal_by_person.get(pid)
            person_safety = (sorted([*shift_safety_shared, *_prep_safety_policies(extra_safety)],
                                    key=lambda item: item[0])
                             if extra_safety else shift_safety_shared)
            has_ext = pid in external_commitment_people
            if person_safety and (mine or has_ext):
                prev_end = max((b for _, _, _, b in mine if b <= start), default=None) if mine else None
                next_start = min((a for _, _, a, _ in mine if a >= end), default=None) if mine else None
                for _, policy, kind, req_td, from_ids, to_ids in person_safety:
                    if kind in {'min_rest', 'travel_buffer'}:
                        if (not has_ext
                                and (prev_end is None or start - prev_end >= req_td)
                                and (next_start is None or next_start - end >= req_td)):
                            continue
                    elif not mine:
                        continue
                    if not policy_applies(index['fast'], policy, pid, shift, start, end) or exception_for(index['fast'], policy, pid, start, end):
                        continue
                    if entries is None:
                        candidate = {**slot, 'person_id': pid, 'fixed': False, 'id': 'candidate-' + pid, 'shift_id': shift['id']}
                        entries = sorted([*mine, (shift, candidate, start, end)], key=lambda row: (row[2], row[3], row[0]['id']))
                    if kind in {'min_rest', 'travel_buffer'}:
                        rule = policy['definition']['rule']
                        policy_entries = (entries if has_ext
                                          else [e for e in entries if e[3] > start - req_td and e[2] < end + req_td])
                        selected, _ = workload_selected(index['fast'], policy, pid, policy_entries)
                        for gap in workload_gaps(index['fast'], rule, selected, {shift['id']}):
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
                        candidate_day = participation_start_day(candidate, zone)
                        for other, participant, other_start, other_end in entries:
                            if other['id'] == shift['id']:
                                continue
                            other_type = other['assignment_type_id']
                            if not ((shift_type_id in to_ids and other_type in from_ids)
                                    or (shift_type_id in from_ids and other_type in to_ids)):
                                continue
                            other_day = participation_start_day(participant, zone)
                            if (shift_type_id in to_ids and other_type in from_ids
                                    and candidate_day == other_day + timedelta(days=1)) or (
                                    shift_type_id in from_ids and other_type in to_ids
                                    and other_day == candidate_day + timedelta(days=1)):
                                from_id, to_id, detail_start, detail_end = (
                                    (other['id'], shift['id'], other_start, end)
                                    if shift_type_id in to_ids
                                    else (shift['id'], other['id'], start, other_end))
                                return {'code': 'FORBIDDEN_TRANSITION', 'rule_id': reported_rule_id(policy),
                                        'start': detail_start.isoformat(), 'end': detail_end.isoformat(),
                                        'detail': {'from_shift_id': from_id, 'to_shift_id': to_id}}
        for policy in weekend_policies:
            if entries is None:
                candidate = {**slot, 'person_id': pid, 'fixed': False, 'id': 'candidate-' + pid, 'shift_id': shift['id']}
                entries = sorted([*mine, (shift, candidate, start, end)], key=lambda row: (row[2], row[3], row[0]['id']))
            rule = policy['definition']['rule']
            if rule['maximum'] >= 1:
                w_lo, w_hi = start - timedelta(days=10), end + timedelta(days=10)
                w_spec = (rule.get('weekend_start', 5), rule.get('weekend_days', 2))
                has_nearby_weekend = False
                for other_sh, _, a, b in mine:
                    if a < w_hi and b > w_lo:
                        wkey = (other_sh['id'], a, b, w_spec)
                        is_wk = weekend_shift_cache.get(wkey)
                        if is_wk is None:
                            is_wk = bool(presence_weekends([(a, b)], org_zone_name, rule))
                            weekend_shift_cache[wkey] = is_wk
                        if is_wk:
                            has_nearby_weekend = True
                            break
                if not has_nearby_weekend:
                    continue
            if not policy_applies(index['fast'], policy, pid, shift, start, end):
                continue
            selected, _ = workload_selected(index['fast'], policy, pid, entries)
            proposed = list(workload_weekend_violations(index['fast'], policy, pid, selected, {shift['id']}))
            if not proposed:
                continue
            key = (pid, policy['id'], repr(policy.get('template_line')), counting_key(policy),
                   tuple((row['id'], repr(person)) for row, person, _, _ in mine))
            known = index.setdefault('replacement_weekend_baselines', {})
            if key not in known:
                selected, _ = workload_selected(index['fast'], policy, pid, mine)
                known[key] = {window for window in workload_weekend_violations(
                    index['fast'], policy, pid, selected, {row['id'] for row, _, _, _ in mine})
                    if not exception_for(index['fast'], policy, pid, window[0], window[1])}
            if any(window not in known[key] and not exception_for(index['fast'], policy, pid, window[0], window[1])
                   for window in proposed):
                return {'code': 'CONSECUTIVE_WEEKENDS', 'rule_id': reported_rule_id(policy)}
        return None

    pairing_check_trainees = ([t for t in kept
                               if not t.get('supervisor_person_id')
                               or (replaced and t.get('supervisor_person_id') == replaced['person_id'])]
                              if best and strict_session_safety and definition.get('supervision') else ())
    sup_cap_id = (definition.get('supervision') or {}).get('capability_id')
    pairing_precomputed = None
    non_sup_full_blocker = ...

    def pairing_blocker(candidate):
        """Skip a best-mode trial only when it provably creates an unpaired trainee obligation."""
        nonlocal pairing_precomputed, non_sup_full_blocker
        if not pairing_check_trainees:
            return None
        cand_start, cand_end = aware(candidate['start']), aware(candidate['end'])
        cand_pid = candidate['person_id']
        cand_has_sup_grant = (sup_cap_id is None or any(
            g.get('capability_id') == sup_cap_id for g in rows_of['grants'].get(cand_pid, ())))
        if not cand_has_sup_grant and cand_start == start and cand_end == end and non_sup_full_blocker is not ...:
            return non_sup_full_blocker
        if pairing_precomputed is None:
            kept_target = dict(shift, participants=kept)
            kept_data = {**index['fast'], '_supervision_commitments': _trial_supervision_commitments(index['fast'], shift, kept)}
            items = []
            for trainee in pairing_check_trainees:
                for t_lo, t_hi in trainee_intervals(kept_data, kept_target, trainee):
                    items.append((trainee, t_lo, t_hi))
            pairing_precomputed = (kept_data, kept_target, items, {})
        kept_data, kept_target, items, span_cache = pairing_precomputed
        if not items:
            if not cand_has_sup_grant and cand_start == start and cand_end == end:
                non_sup_full_blocker = None
            return None
        target = None
        cand_data = None
        for trainee, t_lo, t_hi in items:
            lo, hi = max(t_lo, cand_start), min(t_hi, cand_end)
            if lo >= hi:
                continue
            span_key = (trainee['person_id'], lo, hi)
            if span_key not in span_cache:
                kept_avail = rule_coverage_people(kept_data, kept_target, lo, hi)
                trainee_present = any(row['person_id'] == trainee['person_id'] for row in kept_avail)
                kept_sups = ({row['person_id'] for row in kept_avail
                              if qualified_supervisor(kept_data, kept_target, row, lo, hi)}
                             if trainee_present else frozenset())
                base_obligations = ([(message, reported_rule_id(policy) if policy else None)
                                     for message, policy in pairing_obligations(
                                         kept_data, kept_target, trainee, kept_sups, lo, hi, kept_data['_counted_policies'])
                                     if policy is None or policy['definition'].get('severity', 'mandatory') == 'mandatory']
                                    if trainee_present else ())
                span_cache[span_key] = (trainee_present, kept_sups, base_obligations)
            trainee_present, kept_sups, base_obligations = span_cache[span_key]
            if not trainee_present:
                continue
            if cand_has_sup_grant:
                if cand_data is None:
                    target = dict(shift, participants=kept + [candidate])
                    cand_data = {**index['fast'], '_supervision_commitments': _trial_supervision_commitments(
                        index['fast'], shift, target['participants'])}
                cand_is_sup = (any(row['person_id'] == cand_pid for row in rule_coverage_people(
                    cand_data, dict(shift, participants=[candidate]), lo, hi))
                    and qualified_supervisor(cand_data, target, candidate, lo, hi))
            else:
                cand_is_sup = False
            if cand_is_sup:
                supervisor_ids = kept_sups | {cand_pid}
                obligations = [(message, reported_rule_id(policy) if policy else None)
                               for message, policy in pairing_obligations(
                                   cand_data, target, trainee, supervisor_ids, lo, hi, cand_data['_counted_policies'])
                               if policy is None or policy['definition'].get('severity', 'mandatory') == 'mandatory']
            else:
                obligations = base_obligations
            if not obligations:
                continue
            base_rows = (partial_session_baseline()[0] if can_partial_plain_base
                         else finding_observations(safety_baseline()))
            existing = {f.get('rule_id') for f in base_rows
                        if f['code'] == 'SUPERVISION_PAIRING' and f.get('person_id') == trainee['person_id']}
            new_obligation = next(((message, rule_id) for message, rule_id in obligations if rule_id not in existing), None)
            if new_obligation is None:
                continue  # Existing or interval-sensitive obligations retain the full covered comparison.
            message, rule_id = new_obligation
            found = {'code': 'SUPERVISION_PAIRING', 'severity': 'error', 'rule_id': rule_id,
                     'message': message,
                     'person_id': trainee['person_id'], 'shift_id': shift['id'],
                     'start': lo.isoformat(), 'end': hi.isoformat()}
            if not cand_has_sup_grant and cand_start == start and cand_end == end:
                non_sup_full_blocker = found
            return found
        if not cand_has_sup_grant and cand_start == start and cand_end == end:
            non_sup_full_blocker = None
        return None

    def check(pid, mine, week, hours, qualification=None, exclusion=None, *, cover=False):
        def explained(row, report=None):
            if not include_reason_short:
                return ({**row, 'findings': row['findings'][:MAX_CANDIDATE_REASONS]} if 'findings' in row else row)
            return {**row, 'lead_failures': lead_failures, 'reason_short': candidate_reason_short(row, (report or {}).get('rows', []),
                timezone=source['organisation']['timezone'], types=source.get('types'))}
        def reason(finding):
            row = {'code': finding['code'], 'kind': REASON_KIND.get(finding['code'], 'RULE'),
                   'severity': finding['severity'], 'rule_id': finding['rule_id'],
                   'rule_version': finding.get('rule_version'),
                   'remediation_type': finding.get('remediation_type') or remediation_type_for(
                       finding['code'], detail=finding.get('detail')),
                   'message': finding['message'], 'detail': finding.get('detail'),
                   'start': finding['start'], 'end': finding['end']}
            # Keep session-only identity and bind displaced-person workload findings to their owner.
            subject = finding.get('person_id')
            if subject != pid or _quota_finding(finding) or _standalone_balance_finding(finding):
                row.update(person_id=subject, shift_id=finding.get('shift_id'))
            return row
        person = source['people'][pid]
        prev = [d[3] for d in mine if d[3] <= start]
        nxt = [d[2] for d in mine if d[2] >= end]
        candidate = {**slot, 'person_id': pid, 'fixed': False,
                     'supervisor_person_id': replaced.get('supervisor_person_id') if retain_assignment and replaced else None,
                     'team_lead': bool(replaced.get('team_lead')) if retain_assignment and replaced else False,
                     'id': 'candidate-' + pid, 'shift_id': shift['id']}
        if shift_has_lead:
            lead_failures = leadership.nomination_failures(lead_data, lead_duty, candidate, boundaries=lead_boundaries)
        else:
            lead_failures = [{'start': aware(candidate['start']).isoformat(),
                              'end': aware(candidate['end']).isoformat(),
                              'code': 'LEAD_NOT_ENABLED',
                              'message': 'This duty has no team lead at that time',
                              'sources': []}]
        candidate_participants = kept + [candidate]
        info = {'person_id': pid, 'display_name': person['display_name'], 'rota_hours': round(hours, 1), 'week_hours': round(week, 1),
                'rest_before_hours': round((start - max(prev)).total_seconds() / 3600, 1) if prev else None,
                'rest_after_hours': round((min(nxt) - end).total_seconds() / 3600, 1) if nxt else None,
                'can_lead': not lead_failures}
        if finding is not None:
            info['resolves'] = None
        failures = None if exclusion is not None else (qualification_failures(index['fast'], pid, shift, definition, start, end)
                                                       if qualification is None else qualification)
        if exclusion is not None:
            code = exclusion['code']
            eligibility = {'PERSON_INACTIVE', 'MEMBERSHIP_MISSING', 'RANK_NOT_ALLOWED', 'ELIGIBILITY_MISSING', 'PROGRAMME_MISSING'}
            message = ((QUALIFICATION_TEXT.get(code) or 'Not eligible for this duty.') if code in eligibility
                       else blocker_text(code))
            exclusion_finding = {'code': code, 'kind': 'NOT ELIGIBLE' if code in eligibility else REASON_KIND.get(code, 'RULE'),
                                 'severity': 'error', 'rule_id': exclusion.get('rule_id'),
                                 'rule_version': exclusion.get('rule_revision'),
                                 'remediation_type': remediation_type_for(code, detail=exclusion.get('detail')),
                                 'message': message,
                                 'start': exclusion.get('start', shift['start']), 'end': exclusion.get('end', shift['end'])}
            if exclusion.get('detail') is not None:
                exclusion_finding['detail'] = exclusion['detail']
            if prohibits_override is None or prohibits_override(pid, exclusion_finding):
                return explained({**info, 'status': 'blocked', 'fills': False, 'findings': [exclusion_finding]})
        if failures:
            reasons = [{'code': f['code'], 'kind': 'NOT ELIGIBLE', 'severity': 'error', 'rule_id': None,
                        'rule_version': None, 'remediation_type': remediation_type_for(f['code']),
                        'start': shift['start'], 'end': shift['end'],
                        'message': QUALIFICATION_TEXT.get(f['code'])
                        or 'Not eligible for ' + (services.get(f.get('service_id')) or {}).get('name', 'this service') + '.'}
                       for f in failures]
            return explained({**info, 'status': 'blocked', 'fills': False, 'findings': reasons})
        own = {d[0]['id'] for d in mine}
        subjects = {pid} | outgoing
        quota_scope = {'quota_subjects': subjects, 'quota_dates': quota_dates, '_quota_cache': quota_cache}

        def build_quota_source(subject_pid, target_shift):
            if not index['fast']['_quota_policies'] or (not matching_quota_policies and not quota_limit_exceeded):
                return None
            if has_exclude_fixed_schedule_quota:
                return {**quota_facts,
                        'shifts': [target_shift if row['id'] == shift['id'] else row for row in index['fast']['shifts']]}
            _ensure_quota_facts()

            def quota_person_shifts(subject):
                # The placement changes attendance, while proration still reads the complete session plan.
                unchanged_duties = {row['id']: row for row, _, _, _ in duties.get(subject, ()) if row['id'] != shift['id']}
                if subject == subject_pid and target_shift['id'] in order_of:
                    unchanged_duties[target_shift['id']] = target_shift
                return (unchanged_duties[sid] for sid in sorted(unchanged_duties, key=order_of.__getitem__))

            return {**quota_facts, '_quota_person_shifts': quota_person_shifts,
                    '_quota_participant_count': quota_facts['_quota_participant_count'] + int(replaced is None)}

        maybe_trainee = bool(supervision_cfg) and (
            candidate.get('participation') == 'trainee'
            or bool(trainee_category_ids & person_category_ids.get(pid, frozenset()))
        )
        if maybe_trainee or supervision_plan is not _DEFAULT_SUPERVISION_PLAN:
            extra_kw = {'defer_warn_quota': best and not cover} if supervision_plan is _DEFAULT_SUPERVISION_PLAN else {}
            planned = supervision_plan(index, shift, kept, candidate, info, selected=supervisor_person_id,
                                       retain=retain_assignment, resolution_keys=resolution_keys, require_proposal=best,
                                       quota_scope=quota_scope, check_quota_baseline=quota_findings,
                                       quota_source_fn=build_quota_source,
                                       outgoing_changes_fn=(lambda: outgoing_changes(canonical_compare=True)) if replaced else None,
                                       replaced=replaced, **extra_kw)
        else:
            planned = None
        if planned is not None:
            if planned.pop('_deferred_warn', False):
                return explained(planned), False
            return explained(planned)
        blocker = pairing_blocker(candidate)
        if blocker is not None:
            return explained({**info, 'status': candidate_status([blocker]), 'fills': False, 'findings': [reason(blocker)]})
        trainee = maybe_trainee and is_trainee(index['fast'], supervision_cfg,
                                               {'person_id': pid, 'participation': 'staff'}, start, end)
        if (can_partial_plain_base and not (near & own)
                and pid not in index.get('external_commitment_people', ())):
            # Single-pass partial trial: checks only this shift's session rules + this person's window rules,
            # preserving unchanged() filtering whenever any finding survives the shared baselines.
            scoped_mine = scoped_duties(pid, mine)
            before_w = [d[0]['id'] for d in scoped_mine if d[0]['start'] < shift['start']][-1:]
            after_w = [d[0]['id'] for d in scoped_mine if d[0]['start'] > shift['start']][:1]
            own_w = {d[0]['id'] for d in scoped_mine}
            keep_ids = (near | own_w | {shift['id']}) & by_id.keys()
            keep = [by_id[sid] for sid in sorted(keep_ids, key=order_of.__getitem__)]
            target = dict(shift, participants=candidate_participants)
            trial_shifts = [target if row['id'] == shift['id'] else row for row in keep]
            trial_focus = [shift['id'], *before_w, *after_w]
            partial_people = session_people | {pid}
            trial_view = _build_filtered_trial_view(keep, pid, include_kept_policies=True,
                                                    trial_people=partial_people)
            candidate_commitments = _trial_supervision_commitments(index['fast'], shift, candidate_participants)
            eval_payload = {
                **trial_view,
                'shifts': trial_shifts,
                'focus_ids': trial_focus,
                'person_rule_subjects': {pid},
                'quota_subjects': (),
                '_skip_staffing_quota': True,
                'skip_coverage': False,
                '_supervision_commitments': candidate_commitments,
                '_reuse_supervision_commitments': True,
                '_partial': {
                    'shifts': {shift['id']},
                    'people': {pid},
                    'setup_cache': setup_cache,
                    'include_resources': bool(index.get('has_resources')),
                    'mandatory_order_groups': (frozenset(trial_focus), frozenset(s['id'] for s in trial_shifts), ()),
                },
            }
            checked = evaluate(eval_payload, explain_findings=False, trial_cache=trial_cache)
            cand_person_findings = [f for f in checked['person_findings'] if f.get('person_id') == pid]
            resource_findings = [f for f in checked['person_findings'] if f.get('person_id') is None]
            base_sess_rows, base_resource_rows, base_people = partial_session_baseline()
            rot_leave_by_pid = index.get('rotation_leave_findings_by_person')
            if rot_leave_by_pid:
                extra_rot_leave = [f for rpid in (partial_people - base_people) for f in rot_leave_by_pid.get(rpid, ())]
            else:
                extra_rot_leave = ()
            sess_baseline = {'findings': [*base_sess_rows, *extra_rot_leave] if extra_rot_leave else base_sess_rows,
                             '_plain_findings': True}
            session_changes = _new_candidate_findings(
                sess_baseline, {'findings': checked['session_findings'], '_plain_findings': False}
            )
            resource_changes = (_new_candidate_findings(
                {'findings': base_resource_rows, '_plain_findings': True},
                {'findings': resource_findings, '_plain_findings': False},
            ) if (strict_session_safety and resource_findings) else [])
            if not strict_session_safety:
                session_changes = [f for f in session_changes if f.get('person_id') is not None]
            non_cov_session = [f for f in session_changes if not _is_coverage_pass_finding(f)]
            cov_session = [f for f in session_changes if _is_coverage_pass_finding(f)]
            if not cand_person_findings:
                person_changes = []
            elif not mine:
                person_changes = [f for f in finding_observations({'findings': cand_person_findings})
                                  if f.get('severity') in {'error', 'warning'}]
            else:
                stored_by_person = (index.get('stored_findings_by_person')
                                    if evaluate is _DEFAULT_EVALUATE else None)
                ws_focus = index.get('workspace_focus_set', ())
                if (stored_by_person is not None and replaced is None
                        and all(d[0]['id'] in ws_focus for d in mine)):
                    person_base_rows = stored_by_person.get(pid, ())
                else:
                    p_cache = index.setdefault('partial_plain_person_baselines', {})
                    p_key = (pid, tuple(d[0]['id'] for d in scoped_mine))
                    if p_key not in p_cache:
                        own_shifts = [by_id[sid] for sid in sorted(own_w & by_id.keys(), key=order_of.__getitem__)]
                        own_focus = [s['id'] for s in own_shifts]
                        p_view = _build_filtered_trial_view(own_shifts, pid, include_kept_policies=False,
                                                            trial_people={pid})
                        p_checked = evaluate({
                            **p_view, 'shifts': own_shifts, 'focus_ids': own_focus,
                            'person_rule_subjects': {pid}, 'quota_subjects': (),
                            '_skip_staffing_quota': True, '_reuse_supervision_commitments': True,
                            '_staffing_baseline': 'person_baseline',
                            '_partial': {'shifts': set(), 'people': {pid}, 'setup_cache': setup_cache},
                        }, explain_findings=False, trial_cache=trial_cache) if own_shifts else {'person_findings': []}
                        p_cache[p_key] = [f for f in finding_observations({'findings': p_checked['person_findings']})
                                          if f.get('person_id') == pid]
                    person_base_rows = p_cache[p_key]
                person_changes = _new_candidate_findings(
                    {'findings': list(person_base_rows), '_plain_findings': True},
                    {'findings': cand_person_findings, '_plain_findings': False},
                )
            if person_changes:
                # Re-run person rules on the exact same focus/shifts without the candidate to filter any existing
                # focus-dependent finding (TIME_OVERLAP, EXTERNAL_CLASSIFICATION_UNKNOWN, etc.).
                u = evaluate({
                    **trial_view,
                    **_isolate_snapshot_caches(trial_view),
                    'shifts': keep,
                    'focus_ids': trial_focus,
                    'person_rule_subjects': {pid},
                    'quota_subjects': (),
                    'skip_coverage': True,
                    '_supervision_commitments': index['fast']['_supervision_commitments'],
                    '_reuse_supervision_commitments': True,
                    '_staffing_baseline': 'candidate_baseline',
                    '_partial': {
                        'shifts': set(),
                        'people': {pid},
                        'setup_cache': setup_cache,
                    },
                }, explain_findings=False, trial_cache=trial_cache)
                u_person = [f for f in u['person_findings'] if f.get('person_id') == pid]
                left = {
                    (_candidate_finding_key(f), f['severity'])
                    for f in _new_candidate_findings(
                        {'findings': u_person, '_plain_findings': False},
                        {'findings': cand_person_findings, '_plain_findings': False},
                    )
                }
                person_changes = [f for f in person_changes if (_candidate_finding_key(f), f['severity']) in left]
            quota_report = None
            base_quota = None
            q_checked = None
            time_overlaps = [f for f in person_changes if f.get('code') == 'TIME_OVERLAP']
            other_person_changes = [f for f in person_changes if f.get('code') != 'TIME_OVERLAP']
            new = [*time_overlaps, *non_cov_session, *other_person_changes, *resource_changes]
            already_blocked_best = best and (
                any(f['severity'] == 'error' for f in new)
                or (strict_session_safety and any(f['severity'] == 'error' for f in cov_session))
            )
            already_warn_best = (
                best and not cover and not already_blocked_best
                and (any(f['severity'] == 'warning' for f in new)
                     or (strict_session_safety and any(f['severity'] == 'warning' for f in cov_session)))
            )
            if already_blocked_best:
                return explained({**info, 'status': 'blocked', 'fills': False,
                                  'findings': [reason(f) for f in new]}, None), False
            if already_warn_best:
                # Cannot be 'ok'; defer quota/outgoing checks until/unless pass 2 falls back to this candidate.
                return explained({**info, 'status': 'warn', 'fills': False,
                                  'findings': [reason(f) for f in new]}, None), False
            if not already_blocked_best:
                if index['fast']['_quota_policies'] and (quota_source := build_quota_source(pid, target)) is not None:
                    base_quota = quota_findings(subjects)
                    q_checked = evaluate({**index['fast'], **quota_scope, **quota_source,
                                          '_reuse_supervision_commitments': True},
                                         quota_only=True, quota_goals=True, explain_findings=False, trial_cache=trial_cache)
                    quota_report = q_checked.get('quota_report')
                    new.extend(_new_candidate_findings(base_quota, q_checked))
                elif evaluate is not _DEFAULT_EVALUATE:
                    quota_findings(subjects)
                if replaced and (removed := outgoing_changes()):
                    seen = {(_candidate_finding_key(f), f['severity']) for f in new}
                    new.extend(f for f in removed if (_candidate_finding_key(f), f['severity']) not in seen)
            if not strict_session_safety:
                new = [f for f in new if f.get('person_id') is not None]
            if q_checked is not None:
                new = _with_unresolved_quotas(new, q_checked, base_quota)
            status = candidate_status(new)
            fills = False
            can_offer_override = (status == 'blocked' and prohibits_override is not None
                                  and not any(prohibits_override(pid, f) for f in new))
            if trainee or can_offer_override or status != 'blocked':
                if strict_session_safety and cov_session:
                    seen = {(_candidate_finding_key(f), f.get('severity')) for f in new}
                    for covered_finding in cov_session:
                        ckey = (_candidate_finding_key(covered_finding), covered_finding.get('severity'))
                        if ckey not in seen:
                            new.append(covered_finding)
                            seen.add(ckey)
                status = candidate_status(new)
                fills = status != 'blocked' and not any(r.get('places_open', 0) > 0 for r in checked['coverage'])
                if resolution_keys is not None:
                    info['resolves'] = _resolves_target(
                        {'findings': [*checked['session_findings'], *cand_person_findings, *resource_findings]},
                        resolution_keys)
            return explained({**info, 'status': status, 'fills': fills,
                              'findings': [reason(f) for f in new]}, quota_report), True
        before = [d[0]['id'] for d in mine if d[0]['start'] < shift['start']][-1:]
        after = [d[0]['id'] for d in mine if d[0]['start'] > shift['start']][:1]
        keep_ids = (near | own | {shift['id']}) & by_id.keys()
        keep = [by_id[sid] for sid in sorted(keep_ids, key=order_of.__getitem__)]
        reduced = _build_filtered_trial_view(keep, pid, include_kept_policies=False)
        full_boundary_inputs = reduced.get('_trial_boundary_inputs')
        reduced.update(**quota_scope, focus_ids=[shift['id'], *before, *after], person_rule_subjects={pid},
                       _allow_session_cache_with_skip_coverage=True, skip_coverage=True)
        base_trial = {**reduced, 'shifts': keep}
        base_trial.update(_supervision_commitments=supervision_commitments(base_trial),
                          _reuse_supervision_commitments=True)
        candidate_commitments = _trial_supervision_commitments(base_trial, shift, candidate_participants)
        target = dict(shift, participants=candidate_participants)
        trial_data = {**reduced, '_supervision_commitments': candidate_commitments,
                      '_reuse_supervision_commitments': True,
                      'shifts': [target if row['id'] == shift['id'] else row for row in keep]}
        base_quota = quota_findings(subjects)

        def unchanged(view, marker, quota=()):
            """The same check on the same sessions without the candidate; with_person_baseline drops goal rows."""
            return with_person_baseline(evaluate({**view, **_isolate_snapshot_caches(view), '_staffing_baseline': marker},
                                                 explain_findings=False,
                                                 session_cache=session_cache_for(view['policies']),
                                                 trial_cache=trial_cache), pid, mine, quota)
        # Proration needs all scheduled days, and replacement counts also need the outgoing person's other duties.
        quota_source = build_quota_source(pid, target)
        goal_source = None
        if index['balance_goals']:
            # A placement changes attendance in the same complete goal window and eligible population.
            goal_source = {**index['fast'], 'person_rule_subjects': subjects,
                           'shifts': [target if row['id'] == shift['id'] else row for row in index['fast']['shifts']],
                           '_supervision_commitments': _trial_supervision_commitments(index['fast'], shift, candidate_participants)}
        trial = evaluate(trial_data, quota_source=quota_source, goal_source=goal_source,
                         explain_findings=False, session_cache=session_cache_for(reduced['policies']),
                         trial_cache=trial_cache)
        # Lazy person baseline: skip with_person_baseline when session+quota baseline already clears all findings.
        base_session_and_quota = {**safety_baseline(),
                                  'findings': [*finding_observations(safety_baseline()), *finding_observations(base_quota)],
                                  '_plain_findings': True}
        new = _new_candidate_findings(base_session_and_quota, trial)
        if new:
            if mine:
                baseline_with_person = with_person_baseline(safety_baseline(), pid, mine, finding_observations(base_quota))
                new = _placement_findings(baseline_with_person, trial, lambda: unchanged(
                    {**base_trial, 'quota_subjects': ()}, 'candidate_baseline', finding_observations(base_quota)))
            else:
                left = {(_candidate_finding_key(f), f['severity']) for f in _new_candidate_findings(
                    unchanged({**base_trial, 'quota_subjects': ()}, 'candidate_baseline', finding_observations(base_quota)),
                    trial)}
                new = [f for f in new if (_candidate_finding_key(f), f['severity']) in left]
        if replaced and (removed := outgoing_changes()):
            seen = {(_candidate_finding_key(f), f['severity']) for f in new}
            new.extend(f for f in removed if (_candidate_finding_key(f), f['severity']) not in seen)
        if not strict_session_safety:
            new = [finding for finding in new if finding.get('person_id') is not None]
        new = _with_unresolved_quotas(new, trial, base_quota)
        status = candidate_status(new)
        fills = False
        # Recheck session/global safety with coverage enabled; reduced candidate checks
        # intentionally skip this expensive path but cannot certify lead/cover safety.
        can_offer_override = (status == 'blocked' and prohibits_override is not None
                              and not any(prohibits_override(pid, f) for f in new))
        if trainee or can_offer_override or status != 'blocked' and (not best or status == 'ok' or cover):
            full = {'policies': index['fast']['policies'], '_active_policies': index['fast']['policies'],
                    '_counted_policies': index['fast']['_counted_policies'], 'skip_coverage': False,
                    '_skip_staffing_quota': True,
                    'focus_ids': [shift['id']], '_policy_group_tiers': index['fast']['_policy_group_tiers'],
                    **({'_trial_boundary_inputs': full_boundary_inputs} if full_boundary_inputs is not None else {})}
            covered = evaluate({**trial_data, **_isolate_snapshot_caches(trial_data), **full},
                               explain_findings=False, session_cache=session_cache_for(full['policies']),
                               trial_cache=trial_cache)
            if strict_session_safety:
                covered_new = _new_candidate_findings(safety_baseline(), covered)
                if covered_new:
                    covered_baseline = with_person_baseline(safety_baseline(), pid, mine) if mine else safety_baseline()
                    covered_new = _placement_findings(covered_baseline, covered, lambda: unchanged(
                        {**base_trial, **full}, 'candidate_covered_baseline'))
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
        return explained({**info, 'status': status, 'fills': fills,
                          'findings': [reason(f) for f in new]}, trial.get('quota_report'))

    def load(pid):
        """(their duties in time order, hours this week, hours in the rota), kept per person and week until they move."""
        mine, known = duties.get(pid, []), index['loads'].setdefault(pid, {})
        if week_lo not in known:
            known[week_lo] = (sum((min(b, week_hi) - max(a, week_lo)).total_seconds() for _, _, a, b in mine if a < week_hi and week_lo < b) / 3600,
                              sum((b - a).total_seconds() for _, _, a, b in mine) / 3600)
        return mine, *known[week_lo]

    if best:
        loads = {pid: load(pid) for pid in named}
        fallback = []
        ordered = sorted(named, key=lambda pid: best_order_key(loads[pid][1], loads[pid][2], pid, shift['id']))
        for pid in ordered:
            if cheap_exclusion(pid, loads[pid][0]) is not None:
                continue
            res = check(pid, *loads[pid], qualification=())
            row, already_covered = res if isinstance(res, tuple) else (res, None)
            if row.get('supervision') is not None:
                if row['supervision']['proposal'] is None:
                    continue
                if already_covered is None and supervision_plan is _DEFAULT_SUPERVISION_PLAN:
                    already_covered = True
            already_covered = bool(already_covered)
            if row['status'] == 'ok':
                return [row], slot
            if row['status'] == 'warn':
                reuse_covered = already_covered and supervision_plan is _DEFAULT_SUPERVISION_PLAN
                fallback.append((pid, row if reuse_covered else None))
        for pid, cached_row in fallback:
            if cached_row is not None:
                return [cached_row], slot
            res = check(pid, *loads[pid], cover=True, qualification=())
            row = res[0] if isinstance(res, tuple) else res
            if row.get('supervision') is not None and row['supervision']['proposal'] is None:
                continue
            if row['status'] != 'blocked':
                return [row], slot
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
            known[pid] = mine, week, hours, cheap_exclusion(pid, mine, qualification=None)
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
            exclusion = cheap_exclusion(pid, mine, qualification=None)
        # Keep an explicit supervision plan visible even when the trainee has
        # an independent live absence/restriction; the final trial still blocks
        # the placement on that factual finding.
        if exclusion and exclusion['code'] in {'UNAVAILABLE', 'RESTRICTION', 'EXTERNAL_ROTATION'} and definition.get('supervision'):
            exclusion = None
        row = check(pid, mine, week, hours, exclusion=exclusion) if exclusion else check(pid, mine, week, hours)
        if isinstance(row, tuple):
            row = row[0]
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
    import json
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
    workspace = scoped(db, m.Workspace, value.workspace_id, actor)
    expected(workspace, value.expected_revision)
    department = db.get(m.Department, workspace.department_id)
    organisation = db.get(m.Organisation, department.organisation_id)
    # Recurring blocking events project from today's local date, and each leaves the inputs at its own end: key both.
    # Never read or write process-local caches inside a write transaction (rolled-back flushes reuse revisions).
    can_cache_why = hasattr(db, 'get_bind') and not _in_write_transaction(db)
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
    if can_cache_why:
        with _WHY_CACHE_LOCK:
            cached = _lru_get(_WHY_SOURCE_CACHE, source_key)
        if cached is not None:
            if _cached_events_current(
                    db, workspace,
                    cached_at=cached['cached_at'],
                    event_window=cached['event_window'],
                    has_recurring_events=cached['has_recurring_events']):
                source = _shallow_snapshot_copy(cached['source'])
            else:
                with _WHY_CACHE_LOCK:
                    _WHY_SOURCE_CACHE.pop(source_key, None)
    if source is None:
        cached_at = m.now() if can_cache_why else None
        source = domain_snapshot(db, workspace)
        if can_cache_why:
            stored = _shallow_snapshot_copy(source)
            event_window = _snapshot_event_window(workspace, source)
            # `projection_expiry` already queried all active recurring blockers across the organisation:
            # reuse its result here instead of running an extra SELECT on cold miss.
            has_recurring_events = bool(
                event_expiry is not None or (event_hint or {}).get('event_local_date') is not None
            )
            why_entry = {
                'source': stored,
                'cached_at': cached_at,
                'event_window': event_window,
                'has_recurring_events': has_recurring_events,
                'weight_bytes': _estimate_snapshot_bytes(stored, with_index=False),
            }
            with _WHY_CACHE_LOCK:
                for old_key in [k for k in _WHY_SOURCE_CACHE if k[0]() is None or k[-1]() is None]:
                    _WHY_SOURCE_CACHE.pop(old_key, None)
                _lru_set(_WHY_SOURCE_CACHE, source_key, why_entry, WHY_SOURCE_CACHE_LIMIT,
                         max_weight=WHY_SOURCE_CACHE_MAX_BYTES,
                         weight_fn=lambda e: e['weight_bytes'])
    require(len(source['focus_ids']) <= MAX_SCOPE_SHIFTS * 2, 'STAFFING_SCOPE_LIMIT', 'Narrow the planning period to see why.', 409)
    # Keep the evidence out of the public result, but let the pure Why phase
    # reuse it instead of evaluating the complete rota again.
    defaults = source['department'].get('generation_defaults')
    source['_why_validation'] = _current_validation(workspace, source, defaults)
    # The answer shows names and the rota's revision, which the input fingerprint leaves out: key it like its source.
    # A check can be stored without a new revision; the answer is made from it.
    if can_cache_why and source_key is not None:
        source['_why_key'] = source_key, (workspace.validation or {}).get('evaluated_at')
    return source, defaults


def why(source, options, value: s.WhyInput) -> dict:
    """The planner's Why tab: for one session everyone in the department, or for one person each of the given sessions,
    sorted into assigned / free / blocked by a rule / unavailable / not eligible with the reasons fill options gives
    (the shared validator; an absence never says why) and, for the first few assigned or free, the score effect.
    Read-only, for anyone who may read the rota's rules; nothing is saved."""
    option_payload = options.model_dump(mode='json') if hasattr(options, 'model_dump') else options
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
                     snapshot_hash(option_payload), WHY_SCORED, WHY_SCORE_WORK, pool_ref)
    if cache_key is not None:
        with _WHY_CACHE_LOCK:
            cached_result = _lru_get(_WHY_RESULT_CACHE, cache_key)
            if cached_result is not None:
                return copy.deepcopy(cached_result)
    from packages.domain.score import placement_effects, schedule_score
    from packages.domain.validation import index_person_rows
    from packages.domain.solver_summary import WHY_GROUPS, why_group
    workspace = source['workspace']
    focus = set(source['focus_ids'])
    by_id = {row['id']: row for row in source['shifts'] if row['id'] in focus}
    require(all(sid in by_id for sid in value.shift_ids), 'NOT_FOUND', 'Session not found in this rota', 404)
    department_people = {row['person_id'] for row in source['memberships'] if row['department_id'] == workspace['department_id']}
    require(value.person_id is None or value.person_id in department_people, 'NOT_FOUND', 'Person not found in this department', 404)
    require(len(department_people) <= MAX_DIRECTORY_MATCHES, 'STAFFING_DIRECTORY_LIMIT', 'Narrow the department to see why.', 409)
    # Assignment trials share request-local fact caches. Keep the complete rota for global normalisation.
    source = {**source, '_person_rows': index_person_rows(source), '_person_dates_cache': {}, '_scope_interval_cache': {},
              '_line_index_cache': {}, '_bucket_keys_cache': {}, '_workload_normalization_cache': {}, '_distribution_cache': {},
              '_allocation_match_cache': {}, '_policy_applies_cache': {}, '_policy_applies_people': True}
    validation = copy.deepcopy(source.get('_why_validation')) if source.get('_why_validation') else None
    if validation and {row['shift_id'] for row in validation.get('coverage', ())} != focus:
        validation = None
    if value.runner_up and value.person_id:
        # Runner-up safety compares alternatives with the exact current source; a stored check can be stale when
        # an input snapshot was refreshed without a matching publication check.
        # shortcut: bypass cached validation for runner-up scoring until the snapshot writer and check writer share
        # one atomic input/check receipt; remove when that receipt is persisted.
        validation = None
    base_score = None
    wanted = {value.person_id} if value.person_id else department_people
    budget, work, sessions, index = WHY_SCORED, WHY_SCORE_WORK, [], people_index(source)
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
                 'participation': p.get('participation', 'staff'), 'supervisor_person_id': p.get('supervisor_person_id'), 'findings': []}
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
                    validation = evaluate(source, explain_findings=False, session_parts=True)
                base_score = schedule_score(source, validation, options, limit=0)
            start, end = index['times'][shift['id']]
            # Recheck simultaneous cover/supervision peers; every person and department report stays complete.
            trial_source = {**source, '_partial': {
                'shifts': {sid for sid, (a, b) in index['times'].items() if sid in focus and a < end and start < b},
                'people': set(source['people']), 'complete': True, 'previous': validation}}
            effects = placement_effects(trial_source, validation, shift['id'], scored, options, base_score=base_score,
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
