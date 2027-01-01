"""Opt-in server-side comparison with a complete, unmodified domain snapshot.

Only ContinuityEvidence is suitable for diagnostics. The rows stay inside the
scheduling boundary, including other departments' published person-time.
"""
from collections import defaultdict
from dataclasses import dataclass, field, fields, replace
from datetime import date, timedelta
from math import ceil
from zoneinfo import ZoneInfo

from sqlalchemy import case, or_, select

from apps.api import models as m, snapshots
from packages.domain import duty_runs, quotas
from packages.domain.accounting_calendars import AccountingCalendar, CadenceResolver
from packages.domain.conditions import active_rules
from packages.domain.input_manifest import digest, digest_rows, shift_input
from packages.domain.overlap import overlap_dates
from packages.domain.period_continuity import (
    ContextDependency,
    ContinuityWindow,
    SchedulePeriodRef,
    resolve_continuity_window,
)
from packages.domain.recurrence import usual_assignee_ids, with_series_state
from packages.domain.time import aware, local_midnight

from . import schedule
from .common import chunked_ids, query_in_chunks, sql_in_read_chunk_size


@dataclass(frozen=True, slots=True)
class ContinuityEvidence:
    window: ContinuityWindow
    context_deps: tuple[ContextDependency, ...]
    manual_only: int
    automatic_only: int
    changed: int

    @property
    def same_duties(self):
        return not (self.manual_only or self.automatic_only or self.changed)


@dataclass(frozen=True, slots=True)
class PrimaryContinuity:
    evidence: ContinuityEvidence
    external: tuple[dict, ...] = field(repr=False)


def _calendar_days(target, calendars):
    """Only the effective scope wins, including a return to the default mid-period."""
    rows = [c for c in calendars if c.organisation_id == target.organisation_id
            and c.department_id in (None, target.department_id) and c.effective_from < target.ends_on
            and (c.effective_to is None or c.effective_to > target.starts_on)]
    resolver = CadenceResolver(rows)
    changes = {(row.slug, max(target.starts_on, row.effective_from)) for row in rows}
    for row in rows:
        if row.department_id and row.effective_to and row.effective_to < target.ends_on and any(
                other.department_id is None and other.slug == row.slug and other.effective_from <= row.effective_to
                and (other.effective_to is None or row.effective_to < other.effective_to) for other in rows):
            changes.add((row.slug, row.effective_to))
    days = 0
    for slug, day in changes:
        start, end = resolver.accounting_window_for_day(target.organisation_id, target.department_id, slug, day)
        days = max(days, (end - start).days)
    return days


def continuity_horizons(target, data, calendars=()):
    """Symmetric rule reach plus the existing elapsed-time and full-block safety bounds."""
    zone = data['organisation']['timezone']
    active = active_rules(data, read_quality={})
    days = max(_calendar_days(target, calendars), duty_runs.context_padding(data))
    for policy in active:
        rule = policy['definition']['rule']
        kind = rule['kind']
        if kind == 'min_rest':
            days = max(days, ceil(rule['hours'] / 24))
        elif kind in ('max_consecutive_days', duty_runs.CAP):
            days = max(days, rule['maximum'] + rule.get('overtime_extension_days', 0))
        elif kind == 'max_consecutive_weekends':
            days = max(days, 7 * rule['maximum'] + rule.get('weekend_days', 0))
        elif kind in ('max_hours', 'max_duties'):
            days = max(days, rule.get('window_days') or 0)

    policies = quotas.applicable_policies(data, active=active)
    if (len(policies) > quotas.MAX_ROWS
            or len({p['id'] for p in policies}) > data.get('quota_policy_limit', quotas.MAX_POLICIES)
            or data.get('quota_context', {}).get('limit_exceeded')):
        raise ValueError('Incomplete quota context')
    for policy in policies:
        first, last = map(date.fromisoformat, quotas.full_window(policy))
        days = max(days, (last - first).days)
    lo, hi = snapshots.snapshot_window(target, zone, padding_days=days)
    for policy in policies:
        first, last = quotas.quota_context_bounds(policy, zone)
        lo, hi = min(lo, first), max(hi, last)
    # Round outwards: an elapsed padding interval can end part-way through a local day.
    tz = ZoneInfo(zone)
    first = lo.astimezone(tz).date()
    last = (hi - timedelta.resolution).astimezone(tz).date() + timedelta(days=1)
    return (target.starts_on - first).days, (last - target.ends_on).days


def _calendars(db, target):
    c = m.AccountingCalendar
    columns = [getattr(c, f.name) for f in fields(AccountingCalendar)]
    query = select(*columns).where(
        c.organisation_id == target.organisation_id,
        or_(c.department_id.is_(None), c.department_id == target.department_id),
        c.effective_from < target.ends_on, or_(c.effective_to.is_(None), c.effective_to > target.starts_on))
    return [AccountingCalendar(**row) for row in db.execute(query).mappings()]


def _period(row, organisation, end=None, publication=None):
    return SchedulePeriodRef(
        row.id, organisation, row.department_id, row.starts_on, end or row.ends_on, row.lane,
        'published' if publication or row.status == 'published' else 'draft', row.revision,
        digest([row.content_revision, row.baseline_fingerprint, publication.fingerprint if publication else None]))


def _drafts(db, target, first, last):
    w = m.Workspace
    query = select(w.id, w.department_id, w.starts_on, w.ends_on, w.status, w.lane,
                   w.revision, w.content_revision, w.baseline_fingerprint).where(
        w.department_id == target.department_id, w.id != target.period_id, w.lane == 'primary',
        w.starts_on < last, w.ends_on > first, or_(w.starts_on < target.starts_on, w.ends_on > target.ends_on),
        *snapshots.context_draft_clauses(include_sandboxes=False))
    return [_period(row, target.organisation_id) for row in db.execute(query)]


def _issued(db, target, workspace, departments, lo, hi, zone):
    # Include every possible issuing offset. A later zone change must not move
    # the cut-off for a partially replaced publication.
    publications = snapshots.external_publications(db, workspace, departments, lo, hi, None)
    w, s, p = m.Workspace, m.Shift, m.Publication
    has_live = select(s.id).where(s.workspace_id == w.id).exists()
    escaped = snapshots.holds_escaped_nul(db, p.snapshot)
    clipped = or_(p.effective_until.is_not(None), w.archived_at.is_not(None),
                  p.id == workspace.replaces_publication_id)
    issued_zone = case((clipped & ~escaped, p.snapshot['timezone'].as_string()))
    query = (select(w.id, w.department_id, p.starts_on, w.status, w.lane, w.revision, w.content_revision,
                    w.baseline_fingerprint, has_live.label('live'), issued_zone.label('zone'),
                    case((clipped, escaped)).label('escaped'))
             .select_from(w).join(p, p.workspace_id == w.id)
             .where(w.department_id == p.department_id, w.department_id.in_(departments),
                    w.lane == 'primary', p.current.is_(True)))
    by_id = {row.id: row for row in query_in_chunks(db, query, p.id, (pub.id for pub in publications))}
    periods, live, frozen, cutoffs = [], [], [], {}
    for pub in publications:
        row = by_id.get(pub.workspace_id)
        if row is None or row.department_id != pub.department_id:
            raise ValueError('Invalid published period scope')
        before = target.starts_on if pub.id == workspace.replaces_publication_id else None
        end = min(schedule.until(pub), before) if before else schedule.until(pub)
        if end <= pub.starts_on:
            continue
        periods.append(_period(row, target.organisation_id, end, pub))
        if row.live and not row.escaped:
            if pub.effective_until or before:
                cutoffs[row.id] = local_midnight(end, row.zone or zone)
            # The batch closure-state reader needs the mapped publication,
            # not the worked-day wrapper whose cut-off is already captured.
            live.append(pub._publication if isinstance(pub, schedule.Worked) else pub)
        else:
            frozen.append((pub, before))
    # Legacy snapshots may be the only source of assignments. PostgreSQL
    # also needs the snapshot fallback for JSON containing escaped NULs.
    issued = {}
    for batch in chunked_ids((p.id for p, _ in frozen), db=db):
        issued.update(schedule.publication_in_force_shifts(db, batch, fallback_zone=zone))
    rows = []
    for pub, before in frozen:
        issued_zone, shifts = issued[pub.id]
        for shift in schedule.in_force_shifts(pub, shifts, issued_zone, before):
            if aware(shift['start']) < hi and aware(shift['end']) > lo:
                rows.append({**shift, 'workspace_id': pub.workspace_id})
    return periods, live, rows, cutoffs


def _select(window, periods, rows, zone):
    """Draft ownership follows session start, even when participation crosses midnight."""
    from bisect import bisect_right

    starts = [local_midnight(s.starts_on, zone) for s in window.segments]
    ends = [local_midnight(s.ends_on, zone) for s in window.segments]
    selected = {}
    for row in rows:
        period = periods[row['workspace_id']]
        if period.status == 'draft':
            start = aware(row['start'])
            index = bisect_right(starts, start) - 1
            if index < 0 or start >= ends[index] or window.segments[index].period_id != period.period_id:
                continue
        if row['id'] in selected:
            raise ValueError('Duplicate continuity duty')
        selected[row['id']] = row
    return sorted(selected.values(), key=lambda r: (aware(r['start']), r['id']))


def _project(db, target, data, departments, selected):
    """Complete the absence window for live series, including overnight duty tails."""
    zone = data['organisation']['timezone']
    lo, hi = snapshots.snapshot_window(target, zone, padding_days=duty_runs.context_padding(data))
    if quota := data.get('quota_context'):
        lo, hi = aware(quota['start']), aware(quota['end'])
    sides = ([], [])
    for row in selected:
        if row.get('series_state_frozen') or not (usual := usual_assignee_ids(row)):
            continue
        start, end = aware(row['start']), aware(row['end'])
        if start < lo:
            sides[0].append((start, min(end, lo), usual))
        if end > hi:
            sides[1].append((max(start, hi), end, usual))

    # Full snapshots already have all rotations and any staged absences. A
    # recorded interval straddling a boundary can appear in both reads.
    extra = {}
    for side in sides:
        if not side:
            continue
        first = min(start for start, _, _ in side)
        last = max(end for _, end, _ in side)
        people = {pid for _, _, usual in side for pid in usual if pid in data['people']}
        for batch in chunked_ids(sorted(people), sql_in_read_chunk_size(db), db=db):
            for item in snapshots.series_availability(db, departments, batch, first, last, zone):
                extra[item['id']] = item
    availability = data['availability']
    if extra:
        for row in availability:
            extra.pop(row.get('id'), None)
        availability = [*availability, *extra.values()]
    return with_series_state({'organisation': data['organisation'], 'shifts': selected,
                              'availability': availability, 'rotations': data['rotations']})['shifts']


def _comparison(target, data, window, periods, rows):
    automatic = {row['id']: shift_input(row) for row in rows}
    manual = {row['id']: shift_input(row) for row in data['shifts'] if row['workspace_id'] != target.period_id}
    content = defaultdict(list)
    for row in automatic.values():
        content[row['workspace_id']].append(row)
    # Also bind empty winning periods and shared-person evidence, without
    # using another department's publication as coverage for this one.
    bound = {p.period_id for p in window.covering_periods} | content.keys()
    deps = {}
    for pid in sorted(bound):
        p = periods[pid]
        fingerprint = digest([p.content_fingerprint, p.starts_on, p.ends_on, p.status, digest_rows(content[pid])])
        deps[pid] = ContextDependency(pid, p.revision, fingerprint)
    covering = tuple(replace(p, content_fingerprint=deps[p.period_id].content_fingerprint)
                     for p in window.covering_periods)
    return ContinuityEvidence(
        replace(window, covering_periods=covering), tuple(deps.values()),
        len(manual.keys() - automatic.keys()), len(automatic.keys() - manual.keys()),
        sum(manual[key] != automatic[key] for key in manual.keys() & automatic.keys()))


def load_primary_continuity(db, workspace, data) -> PrimaryContinuity:
    """Shadow read beside domain_snapshot in the same transaction. Never installs the result."""
    current = data['workspace']
    org = data['organisation']
    departments = snapshots.snapshot_department_ids(db, org['id'])
    if (workspace.lane != 'primary' or workspace.archived_at is not None
            or workspace.status not in (*snapshots.UNPUBLISHED_ROTA_STATES, 'published')
            or workspace.department_id not in departments or current['department_id'] != workspace.department_id
            or current['id'] != workspace.id or current['revision'] != workspace.revision
            or current['starts_on'] != workspace.starts_on.isoformat()
            or current['ends_on'] != (workspace.published_until or workspace.ends_on).isoformat()):
        raise ValueError('Expected a matching active primary snapshot')
    target = _period(workspace, org['id'], date.fromisoformat(current['ends_on']))
    horizons = continuity_horizons(target, data, _calendars(db, target))
    first = target.starts_on - timedelta(days=horizons[0])
    last = target.ends_on + timedelta(days=horizons[1])
    zone = org['timezone']
    lo, hi = local_midnight(first, zone), local_midnight(last, zone)
    issued, live, frozen, cutoffs = _issued(db, target, workspace, departments, lo, hi, zone)
    # Keep a session which began before the first local day but still
    # overlaps it. Its start day determines ownership, never gap coverage.
    earliest, _ = overlap_dates(lo, hi, zone)
    drafts = _drafts(db, target, earliest, last)
    periods = {p.period_id: p for p in (*issued, *drafts)}
    window = resolve_continuity_window(target, horizons, periods.values())
    ownership = window
    if any(p.starts_on < first for p in drafts):
        ownership = resolve_continuity_window(target, ((target.starts_on - earliest).days, horizons[1]), periods.values())
    ids = [p.workspace_id for p in live] + [p.period_id for p in ownership.covering_periods if p.status == 'draft']
    s = m.Shift
    query = select(s).where(s.start < hi, s.end > lo)
    sessions = (row for (row,) in query_in_chunks(db, query, s.workspace_id, ids)
                if row.workspace_id not in cutoffs or aware(row.start) < cutoffs[row.workspace_id])
    rows = snapshots.shift_records(db, sessions)
    external = snapshots.project_external_shifts(db, live, rows)
    selected = _select(ownership, periods, [*external, *frozen], zone)
    projected = _project(db, target, data, departments, selected)
    return PrimaryContinuity(_comparison(target, data, window, periods, projected), tuple(projected))
