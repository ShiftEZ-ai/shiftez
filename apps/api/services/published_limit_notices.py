"""One-time planner notices for in-force rotas published before #4592 with an unapplied mandatory limit (#4619).

Until #4592 (manual-core-96), an open draft evaluated non-safety mandatory limits on the lists captured when the draft
was made. A later change before publication (a holiday added to a date set, a clinic added to a tag, a room moved into
an area, a new rank, etc.) was not applied. Published rotas are intentionally not re-checked under today's settings, so
after the update this check inspects still-in-force pre-#4592 publications once, strictly read-only, and names any
unapplied mandatory limit breach to the department's coordinators without altering the rota or its stored evidence.
"""
from collections import defaultdict
from copy import deepcopy
from datetime import date, timedelta
import logging
import time
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import defer

from apps.api import models as m
from apps.api.snapshots import FAIRNESS_QUALIFICATION_KEYS, _verified_baseline, domain_snapshot, snapshot_inputs
from apps.api.workspace_baselines import _changed_lists, _needs_todays_lists
from packages.domain.conditions import SAFETY_SCOPE_DEFINITIONS
from packages.domain.recurrence import inactive
from packages.domain.rota_summary import before_turn, issue_key
from packages.domain.time import aware
from packages.domain.validation import evaluate, finding_observations
from packages.domain.versioning import is_revision_stamp
from . import schedule
from .common import neutral_rota_name, shortened

log = logging.getLogger('rota.worker')

ACTION = 'published_limit_missed'
# Engine version where #4592 landed: every open draft and publish check from manual-core-96 onward reads today's lists.
TODAYS_LISTS_ENGINE = 96
_CATALOGUE_KINDS = tuple(sorted({*SAFETY_SCOPE_DEFINITIONS.values(), 'operating_calendars', 'services'}))
_HISTORY_KINDS = (*_CATALOGUE_KINDS, 'tags', 'tag.member_add', 'tag.member_remove')
_IN_CHUNK_SIZE = 500  # stay safely below SQLite's bind-parameter limit even with extra filter predicates


def event_key(publication_id: str) -> str:
    # Unique in the outbox: each affected publication is named once, across restarts and concurrent workers.
    return f'published-limit-missed:{publication_id}'


def _published_before_todays_lists(publication) -> bool:
    """Whether this publication predates #4592 (manual-core-96) and has no kept checked_lists."""
    snapshot = publication.snapshot or {}
    if (snapshot.get('fairness_qualification') or {}).get('checked_lists'):
        return False
    version = (publication.validation or {}).get('engine_version')
    # Hashed revision stamps were introduced well after manual-core-96.
    if is_revision_stamp(version, 'manual-core'):
        return False
    if not isinstance(version, str) or not version.startswith('manual-core-'):
        return True
    suffix = version.removeprefix('manual-core-')
    return not suffix.isdigit() or int(suffix) < TODAYS_LISTS_ENGINE


def _load_department_history(db, department_ids, max_when):
    """Batch DefinitionHistory reads once per organisation across all candidate departments."""
    from .planning import chunks

    H = m.DefinitionHistory
    history_by_dept = defaultdict(list)
    all_history_ids_by_dept = defaultdict(lambda: defaultdict(set))
    catalogue_and_tags = (*_CATALOGUE_KINDS, 'tags')
    for chunk in chunks(sorted(set(department_ids)), _IN_CHUNK_SIZE):
        for row in db.scalars(select(H).where(
                H.department_id.in_(chunk), H.kind.in_(_HISTORY_KINDS), H.created_at <= max_when)):
            history_by_dept[row.department_id].append(row)
        for dept_id, kind, object_id in db.execute(select(H.department_id, H.kind, H.object_id).where(
                H.department_id.in_(chunk), H.kind.in_(catalogue_and_tags)).distinct()):
            all_history_ids_by_dept[dept_id][kind].add(object_id)
    return history_by_dept, all_history_ids_by_dept


def _lists_at_publish(db, department_id, frozen_inputs, live_inputs, when, publication, *,
                      history_rows=None, all_history_ids=None):
    """Reconstruct the department lists in force at publication time (`when`) without mutating stored rows."""
    when = aware(when)
    H = m.DefinitionHistory
    if history_rows is None:
        history_rows = list(db.scalars(select(H).where(
            H.department_id == department_id, H.kind.in_(_HISTORY_KINDS), H.created_at <= when)))
    else:
        history_rows = [row for row in history_rows if aware(row.created_at) <= when]

    latest_by_kind = defaultdict(dict)
    member_adds = {}
    member_removes = {}
    for row in history_rows:
        if row.kind == 'tag.member_add':
            member_adds[row.object_id] = row.snapshot
        elif row.kind == 'tag.member_remove':
            member_removes[row.object_id] = row.snapshot
        else:
            prev = latest_by_kind[row.kind].get(row.object_id)
            if prev is None or (row.object_revision, aware(row.created_at)) > (prev.object_revision, aware(prev.created_at)):
                latest_by_kind[row.kind][row.object_id] = row

    # Any id with any history row at any time (including after `when`) must come from history <= `when`, never from live.
    if all_history_ids is None:
        all_history_ids = defaultdict(set)
        for kind, object_id in db.execute(select(H.kind, H.object_id).where(
                H.department_id == department_id, H.kind.in_((*_CATALOGUE_KINDS, 'tags'))).distinct()):
            all_history_ids[kind].add(object_id)

    at_publish = {}
    for kind in _CATALOGUE_KINDS:
        rows = {ident: dict(row) for ident, row in (frozen_inputs.get(kind) or {}).items()}
        for object_id, hist in latest_by_kind[kind].items():
            rows[object_id] = dict(hist.snapshot)
        known_history_ids = all_history_ids.get(kind, ())
        for ident, row in (live_inputs.get(kind) or {}).items():
            if row.get('department_id') == department_id and ident not in rows and ident not in known_history_ids:
                created = row.get('created_at')
                if created is None or aware(created) <= when:
                    rows[ident] = dict(row)
        at_publish[kind] = rows

    # Tags: combine baseline/seeded tags with DefinitionHistory metadata and add/remove membership events up to `when`.
    tags = {ident: deepcopy(row) for ident, row in (frozen_inputs.get('tags') or {}).items()}
    for tag in tags.values():
        tag['members'] = {k: list(v) for k, v in (tag.get('members') or {}).items()}
    known_tag_history_ids = all_history_ids.get('tags', ())
    for ident, row in (live_inputs.get('tags') or {}).items():
        if row.get('department_id') == department_id and ident not in tags and ident not in known_tag_history_ids:
            created = row.get('created_at')
            if created is None or aware(created) <= when:
                copied = deepcopy(row)
                copied['members'] = {k: list(v) for k, v in (copied.get('members') or {}).items()}
                tags[ident] = copied
    for object_id, hist in latest_by_kind['tags'].items():
        existing_members = tags.get(object_id, {}).get('members', {})
        tags[object_id] = {**dict(hist.snapshot), 'members': existing_members}

    active_member_tuples = set()
    for object_id, snap in member_adds.items():
        if object_id not in member_removes:
            tag_id, kind, member_id = snap.get('tag_id'), snap.get('kind'), snap.get('member_id')
            if tag_id in tags and kind and member_id:
                active_member_tuples.add((tag_id, kind, member_id))
                bucket = tags[tag_id].setdefault('members', {}).setdefault(kind, [])
                if member_id not in bucket:
                    bucket.append(member_id)
    for object_id, snap in member_removes.items():
        tag_id, kind, member_id = snap.get('tag_id'), snap.get('kind'), snap.get('member_id')
        if (tag_id, kind, member_id) not in active_member_tuples and tag_id in tags and kind:
            bucket = tags[tag_id].get('members', {}).get(kind)
            if bucket and member_id in bucket:
                bucket.remove(member_id)
    for tag in tags.values():
        tag['members'] = {k: sorted(set(v)) for k, v in tag.get('members', {}).items() if v}
    at_publish['tags'] = tags

    # Publish-time qualifications (memberships, grants, rotations, programme_memberships, eligibilities) and department.
    fq = (publication.snapshot or {}).get('fairness_qualification') or {}
    for key in FAIRNESS_QUALIFICATION_KEYS:
        at_publish[key] = fq[key] if key in fq else (live_inputs.get(key) or [])
    at_publish['people'] = live_inputs.get('people') or {}
    departments = {ident: dict(row) for ident, row in (frozen_inputs.get('departments') or {}).items()}
    frozen_dept = (publication.snapshot or {}).get('department') or {}
    if department_id in departments:
        for field in ('operating_calendar_id', 'weekend_days'):
            if field in frozen_dept:
                departments[department_id][field] = deepcopy(frozen_dept[field])
    at_publish['departments'] = departments
    return at_publish


def _merge_days(days: set[date]) -> list[list[str]]:
    """Collapse a non-empty set of dates into sorted contiguous [from_iso, to_iso] spans."""
    ordered = sorted(days)
    spans = []
    start = end = ordered[0]
    for day in ordered[1:]:
        if day == end + timedelta(days=1):
            end = day
        else:
            spans.append([start.isoformat(), end.isoformat()])
            start = end = day
    spans.append([start.isoformat(), end.isoformat()])
    return spans


def _merge_spans(spans: list[tuple[date, date]]) -> list[list[str]]:
    """Merge overlapping or adjacent inclusive (start, end) date spans."""
    if not spans:
        return []
    ordered = sorted(spans)
    merged = [list(ordered[0])]
    for start, end in ordered[1:]:
        if start <= merged[-1][1] + timedelta(days=1):
            if end > merged[-1][1]:
                merged[-1][1] = end
        else:
            merged.append([start, end])
    return [[a.isoformat(), b.isoformat()] for a, b in merged]


def _finding_spans(finding, person_shifts_by_person, tz):
    """Exact local date spans for one breach finding."""
    start_dt = aware(finding['start']).astimezone(tz)
    end_dt = aware(finding['end']).astimezone(tz)
    first_day = start_dt.date()
    last_day = (end_dt - timedelta(microseconds=1)).date() if end_dt > start_dt else first_day
    person_id = finding.get('person_id')
    if finding.get('code') == 'CONSECUTIVE_DAYS' or not person_id:
        return [(first_day, last_day)]
    worked = {day for s_start, s_end, day in person_shifts_by_person.get(person_id, ())
              if s_start < end_dt and s_end > start_dt}
    if worked:
        return [(date.fromisoformat(a), date.fromisoformat(b)) for a, b in _merge_days(worked)]
    return [(first_day, last_day)]


def _missed_for_publication(db, publication, workspace, live_inputs, tz, *,
                            history_rows=None, all_history_ids=None):
    """Return sorted breach records for one pre-#4592 publication, or [] when nothing was missed."""
    if not _published_before_todays_lists(publication):
        return []
    baseline, verified_inputs = _verified_baseline(db, workspace)
    if baseline is None:
        return []
    frozen_inputs = deepcopy(verified_inputs)
    if workspace.input_entries:
        from .workspace_inputs import apply_input_entries
        apply_input_entries(frozen_inputs, workspace.input_entries, workspace.department_id)
    at_publish = _lists_at_publish(db, workspace.department_id, frozen_inputs, live_inputs,
                                   publication.created_at, publication,
                                   history_rows=history_rows, all_history_ids=all_history_ids)
    lists = _changed_lists(frozen_inputs, at_publish, workspace.department_id)
    if not lists[1]:
        return []

    base_data = domain_snapshot(db, workspace, operational=False, include_objectives=False,
                                include_manifest=False, shared_inputs=live_inputs,
                                published_qualifications=True)
    _, changes, tag_views = lists
    memberships = base_data.get('memberships', ())
    needs = any(_needs_todays_lists(policy, memberships, changes, tag_views) for policy in base_data['policies'])
    if not needs and not (changes.keys() & {'categories', 'capabilities', 'programmes'}):
        return []

    check_data = domain_snapshot(db, workspace, operational=False, include_objectives=False,
                                 include_manifest=False, shared_inputs=live_inputs,
                                 published_qualifications=True, published_lists=lists)
    base_result = evaluate(base_data, explain_findings=False, _skip_rounds=True)
    check_result = evaluate(check_data, explain_findings=False, _skip_rounds=True)

    known_keys = set()
    for source in (base_result, publication.validation or {}):
        for finding in finding_observations(source):
            if finding.get('severity') == 'error':
                known_keys.add(issue_key(finding))
                if prior := before_turn(finding):
                    known_keys.add(issue_key(prior))

    new_errors = [
        finding for finding in finding_observations(check_result)
        if finding.get('severity') == 'error' and finding.get('rule_id')
        and issue_key(finding) not in known_keys
        and not ((prior := before_turn(finding)) and issue_key(prior) in known_keys)
    ]
    if not new_errors:
        return []

    focus = set(check_data.get('focus_ids') or ())
    person_shifts = defaultdict(list)
    for shift in check_data.get('shifts') or ():
        if shift['id'] not in focus or inactive(shift):
            continue
        s_start = aware(shift['start']).astimezone(tz)
        s_end = aware(shift['end']).astimezone(tz)
        s_day = s_start.date()
        for participant in shift.get('participants') or ():
            person_shifts[participant['person_id']].append((s_start, s_end, s_day))

    grouped = defaultdict(list)
    for finding in new_errors:
        key = (finding['rule_id'], finding.get('person_id'))
        grouped[key].extend(_finding_spans(finding, person_shifts, tz))

    return [
        {'policy_id': policy_id, 'person_id': person_id, 'days': _merge_spans(spans)}
        for (policy_id, person_id), spans in sorted(grouped.items(), key=lambda item: (item[0][0], item[0][1] or ''))
    ]


def organisations_to_check(db):
    """Unpaused organisations to inspect; reads only the unguarded organisations table."""
    return list(db.scalars(select(m.Organisation.id).where(
        m.Organisation.paused_at.is_(None)).order_by(m.Organisation.id)))


def missed_limits_slice(db, organisation_id, now, *, after_publication_id=None, limit=None, deadline=None, only=None):
    """Inspect a bounded slice of one organisation (already bound on `db`).

    Returns `(found, next_cursor, evaluated, failed)` where:
    - `found` is `[(department_id, publication_id, workspace_id, breaches)]`,
    - `next_cursor` is the last publication ID inspected when more candidates remain (or `None` when done),
    - `evaluated` is how many active candidate publications were evaluated in this slice,
    - `failed` is the publication whose check ended in an error, or `None`. It must be checked again. The slice ends
      there: on PostgreSQL a failed query spoils every later read of its transaction.

    `only` limits the slice to these publication IDs.

    Strictly read-only: never modifies publications, workspaces or stored evidence. Past rotas are skipped.
    """
    from apps.worker import organisation_faults
    from .planning import chunks

    org = db.get(m.Organisation, organisation_id)
    if org is None or org.paused_at is not None:
        return [], None, 0, None
    tz = ZoneInfo(org.timezone)
    today = aware(now).astimezone(tz).date()
    department_ids = list(db.scalars(select(m.Department.id).where(
        m.Department.organisation_id == organisation_id).order_by(m.Department.id)))
    if not department_ids:
        return [], None, 0, None

    # `current_publications(..., today)` selects every in-force publication with `until(pub) > today`,
    # intentionally including future published rotas (`starts_on > today`) so planners are alerted before
    # upcoming shifts begin (matching credential_impact.py and published_operational.py), while skipping
    # past rotas (`until(pub) <= today`).
    pubs = [pub for chunk in chunks(department_ids, _IN_CHUNK_SIZE)
            for pub in schedule.current_publications(db, chunk, today)]
    pre = [pub for pub in pubs if _published_before_todays_lists(pub)
           and (after_publication_id is None or pub.id > after_publication_id)
           and (only is None or pub.id in only)]
    if not pre:
        return [], None, 0, None
    pre.sort(key=lambda pub: pub.id)

    keys = [event_key(pub.id) for pub in pre]
    already = set()
    for chunk in chunks(keys, _IN_CHUNK_SIZE):
        already.update(db.scalars(select(m.Outbox.event_key).where(m.Outbox.event_key.in_(chunk))))
    candidates = [pub for pub in pre if event_key(pub.id) not in already]
    if not candidates:
        return [], None, 0, None

    has_more = limit is not None and len(candidates) > limit
    batch = candidates[:limit] if limit is not None else candidates
    workspaces = {}
    for chunk in chunks(sorted({pub.workspace_id for pub in batch}), _IN_CHUNK_SIZE):
        for row in db.scalars(
                select(m.Workspace).options(defer(m.Workspace.validation), defer(m.Workspace.review_snapshot))
                .where(m.Workspace.id.in_(chunk))):
            workspaces[row.id] = row

    active_batch = []
    for pub in batch:
        workspace = workspaces.get(pub.workspace_id)
        if workspace is None or workspace.status != 'published' or workspace.archived_at is not None:
            continue
        active_batch.append((pub, workspace))
    if not active_batch:
        return [], (batch[-1].id if has_more else None), 0, None

    live_inputs = snapshot_inputs(db, org)
    max_when = max(aware(pub.created_at) for pub, _ in active_batch)
    history_by_dept, all_history_ids_by_dept = _load_department_history(
        db, [pub.department_id for pub, _ in active_batch], max_when)

    found = []
    evaluated = 0
    last_seen_id = None
    for pub, workspace in active_batch:
        if deadline is not None and evaluated > 0 and time.monotonic() >= deadline:
            return found, last_seen_id, evaluated, None
        try:
            breaches = _missed_for_publication(
                db, pub, workspace, live_inputs, tz,
                history_rows=history_by_dept[pub.department_id],
                all_history_ids=all_history_ids_by_dept[pub.department_id])
        except Exception as exc:
            if organisation_faults.everyones(exc):
                raise
            log.warning('published_limit_notice_failed', extra={
                'publication_id': pub.id, 'error_code': type(exc).__name__})
            return found, pub.id, evaluated + 1, pub.id
        evaluated += 1
        last_seen_id = pub.id
        if breaches:
            found.append((pub.department_id, pub.id, pub.workspace_id, breaches))
    return found, (batch[-1].id if has_more else None), evaluated, None


def missed_limits(db, organisation_id, now):
    """For one organisation (already bound on `db`): return [(department_id, publication_id, workspace_id, breaches)].

    Strictly read-only: never modifies publications, workspaces or stored evidence. Past rotas are skipped.
    """
    found, _, _, failed = missed_limits_slice(db, organisation_id, now)
    if failed is not None:
        raise RuntimeError(f'The limits of publication {failed} could not be checked')
    return found


def tell_missed_batch(db, entries):
    """Queue planner notices for a batch of publications in one transaction, once per publication.

    Returns the number of new outbox rows added.
    """
    from .planning import chunks

    if not entries:
        return 0
    deduped = {}
    for department_id, publication_id, workspace_id, breaches in entries:
        deduped.setdefault(event_key(publication_id), (department_id, publication_id, workspace_id, breaches))
    existing = set()
    for chunk in chunks(sorted(deduped), _IN_CHUNK_SIZE):
        existing.update(db.scalars(select(m.Outbox.event_key).where(m.Outbox.event_key.in_(chunk))))
    added = 0
    for key, (department_id, publication_id, workspace_id, breaches) in deduped.items():
        if key in existing:
            continue
        db.add(m.Outbox(department_id=department_id, kind='review', event_key=key, payload={
            'action': ACTION,
            'publication_id': publication_id,
            'workspace_id': workspace_id,
            'breaches': breaches,
        }))
        added += 1
    return added


def _days_text(spans) -> str:
    parts = []
    for start_iso, end_iso in spans:
        a, b = date.fromisoformat(start_iso), date.fromisoformat(end_iso)
        parts.append(f'{a:%a %d %b %Y}' if a == b else f'{a:%a %d %b %Y}–{b:%a %d %b %Y}')
    return ', '.join(parts)


def describe(db, event, *, names=None):
    """Plain planner text naming the rota, limit, person and days without mutating stored evidence."""
    from apps.worker.main import notification_summary
    from .planning import chunks

    payload = event.payload or {}
    workspace = db.get(m.Workspace, payload.get('workspace_id')) if payload.get('workspace_id') else None
    publication = db.get(m.Publication, payload.get('publication_id')) if payload.get('publication_id') else None
    if workspace is not None:
        rota_name = neutral_rota_name(db, workspace)
    elif publication is not None:
        rota_name = f'Version {publication.sequence}'
    else:
        rota_name = 'A published rota'
    title = f'{shortened(rota_name, 150)}: a mandatory limit was not applied'

    breaches = payload.get('breaches') or []
    department_id = getattr(event, 'department_id', None) or (
        workspace.department_id if workspace is not None else publication.department_id if publication is not None else None)
    policy_ids = sorted({row['policy_id'] for row in breaches if row.get('policy_id')})
    policy_names = {}
    for chunk in chunks(policy_ids, _IN_CHUNK_SIZE):
        policy_names.update(db.execute(select(m.Policy.id, m.Policy.name).where(
            *(([m.Policy.department_id == department_id] if department_id else [])),
            m.Policy.id.in_(chunk))).all())
    person_ids = {row['person_id'] for row in breaches if row.get('person_id')}
    if names is None:
        person_names = {}
        missing = sorted(person_ids)
    else:
        person_names = dict(names)
        missing = sorted(person_ids - names.keys())
    for chunk in chunks(missing, _IN_CHUNK_SIZE):
        person_names.update(db.execute(select(m.Person.id, m.Person.display_name).where(
            m.Person.id.in_(chunk))).all())

    entries = []
    for row in breaches:
        limit = policy_names.get(row.get('policy_id'), 'Mandatory limit')
        days = _days_text(row.get('days') or ())
        if pid := row.get('person_id'):
            who = person_names.get(pid, 'Someone')
            entries.append(f'{limit} · {who} · {days}' if days else f'{limit} · {who}')
        else:
            entries.append(f'{limit} · {days}' if days else limit)

    parts = [('', item) for item in entries[:3]]
    more = f' And {len(entries) - 3} more.' if len(entries) > 3 else ''
    suffix = more + ' Published duties have not changed. Open Schedule to review.'
    message = notification_summary('', parts, suffix) if parts else 'Published duties have not changed. Open Schedule to review.'
    return title, message
