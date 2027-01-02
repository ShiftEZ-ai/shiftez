"""Project draft-local effects once, then carry only changed duties into linked checks."""
from collections import Counter

from sqlalchemy import select

from apps.api import models as m
from apps.api.auth import can_read_catalogue
from apps.api.errors import Problem, require
from apps.api.snapshots import DomainSnapshot
from packages.contracts.schemas import PERMISSIONS
from .opening_dates import (department_calendar_matches, impact_participants, project_opening_dates,
                            restoration_holds, safe_restoration)
from .planning import project_series_dates
from .planning_groups import unrestricted
from .series_selection import omitted_by
from .workspace_access import require_edit


def _focused(data):
    focus = set(data['focus_ids'])
    return {r['id']: r for r in data['shifts'] if r['id'] in focus}


def _check_restores(proposed, before):
    # Reinstated defaults reuse the original ID. A rejected attempt must keep that
    # session suspended, whereas a missing session stays absent.
    restored = {sid: row for sid, row in _focused(proposed).items() if sid not in before or
                ((before[sid].get('series_snapshot') or {}).get('defaults_suspended')
                 and not (row.get('series_snapshot') or {}).get('defaults_suspended'))}
    if not restored:
        return proposed, []

    def without(ids):
        if not ids:
            return proposed
        return {**proposed, 'shifts': [before[r['id']] if r['id'] in ids else r for r in proposed['shifts']
                                       if r['id'] not in ids or r['id'] in before],
                'focus_ids': [sid for sid in proposed['focus_ids'] if sid not in ids or sid in before]}

    # Opening hours and calendar attachments can change without a draft refresh.
    current = {**proposed, **proposed.get('_preview_openings', {})}
    held = restoration_holds(current, set(restored))
    checked = without(held)
    if len(held) < len(restored):
        baseline = without(restored)
        if not safe_restoration(baseline, checked):
            held.update({sid: ['REOPEN_UNSAFE'] for sid in restored.keys() - held.keys()})
            checked = baseline
    return checked, [{'shift_id': sid if sid in before else None, 'series_id': restored[sid]['series_id'],
                      'occurrence_on': restored[sid]['occurrence_on'], 'action': 'review', 'reasons': reasons,
                      'skipped': _skipped(restored[sid])} for sid, reasons in held.items()]


def _skipped(row):
    return sorted({r['code'] for r in (row or {}).get('template_skipped') or []})


def project_dates(data, previous_date_sets, set_id, live_series, *, calendar_id, approved):
    workspace = data['workspace']
    if workspace['status'] != 'draft':
        return data, {}, []
    require(department_calendar_matches(data, calendar_id), 'PREVIEW_INPUTS_INCOMPLETE',
            'Refresh the draft department calendar before checking these dates.', 409)
    before = _focused(data)
    # The baseline lists every template, even ones the planner never selected.
    # Saved rows still count as evidence for older drafts with no selection ledger.
    selected = set(data.get('_series_selection') or {})
    selected.update(r['series_id'] for r in before.values() if r.get('series_id'))
    series = [s for s in live_series if s['id'] in selected]
    source = {**data, 'recurring_series': series, '_opening_approved': approved}
    protected = approved or workspace.get('base_publication_id') or workspace.get('accepted_issues')
    try:
        # The series planner reserves protected original seats before placing any restorations.
        proposed, conflicts = project_series_dates(source, previous_date_sets, set_id, can_restore=omitted_by)
        proposed, held = _check_restores(proposed, before)
        proposed, openings = project_opening_dates(proposed, set_id, previous_date_sets=previous_date_sets,
                                                   can_restore=omitted_by)
    except ValueError:
        raise Problem(409, 'PREVIEW_INPUTS_INCOMPLETE', 'Review the draft calendars and resources before retrying.') from None
    after = _focused(proposed)
    delta = {sid: after.get(sid) for sid in sorted(before.keys() | after.keys()) if before.get(sid) != after.get(sid)}
    rows = _effects(series, before, after, delta, conflicts, openings + held, protected)
    if protected or not delta:
        return data, {}, rows
    result = DomainSnapshot(data, read_quality=getattr(data, 'read_quality', None))
    result.update(shifts=proposed['shifts'], focus_ids=proposed['focus_ids'])
    return result, delta, rows


def _effects(series, before, after, delta, conflicts, openings, protected):
    # A restored opening has no saved shift ID. Match by the template's logical day,
    # never by shared start time, and keep distinct holds even when all IDs are null.
    additions = {(r['series_id'], r['occurrence_on']): sid for sid, r in delta.items() if sid not in before}
    effects = {}
    for item in openings:
        if item['action'] == 'unchanged':
            continue
        day = item['series_id'], item['occurrence_on']
        sid = item['shift_id'] or additions.get(day)
        key = sid or day
        reasons = effects.get(key, {}).get('reasons', [])
        effects[key] = {**item, 'shift_id': sid, 'reasons': sorted({*reasons, *item['reasons']})}
    for sid, row in delta.items():
        if sid not in effects:
            source = row or before[sid]
            action = 'omit' if not row else 'suspend' if row['series_snapshot'].get('defaults_suspended') else 'restore'
            effects[sid] = {'shift_id': sid, 'series_id': source['series_id'], 'occurrence_on': source['occurrence_on'],
                            'action': action, 'reasons': []}
    for conflict in conflicts:
        key = conflict['shift_id'] or (conflict['series_id'], conflict['occurrence_on'])
        reasons = effects.get(key, {}).get('reasons', [])
        effects[key] = {**conflict, 'action': 'review', 'reasons': sorted(set(reasons) | {conflict['code']})}
    if protected:
        for effect in effects.values():
            effect.update(action='review', reasons=sorted(set(effect['reasons']) | {'APPROVAL'}))
        after = before
    names = {s['id']: s['name'] for s in series}
    rows = []
    for effect in effects.values():
        sid = effect['shift_id']
        old, new = before.get(sid), after.get(sid)
        rows.append({'shift_id': sid, 'series_id': effect['series_id'], 'series_name': names.get(effect['series_id']),
                     'occurrence_on': effect['occurrence_on'], 'action': effect['action'], 'reasons': effect['reasons'],
                     'before_participants': impact_participants(old) if old else [],
                     'after_participants': impact_participants(new) if new else [],
                     'skipped': effect.get('skipped') or _skipped(new)})
    rows.sort(key=lambda r: (r['occurrence_on'] or '', r['series_id'] or '', r['shift_id'] or ''))
    return rows


def _may_review(db, actor, workspace):
    if not (actor.permits(*PERMISSIONS['planning.draft']) and can_read_catalogue(actor, 'people')):
        return False
    try:
        return unrestricted(db, actor, require_edit(db, actor, workspace))
    except Problem as error:
        if error.code != 'DRAFT_OWNER_ONLY':
            raise
        return False


def visible_sources(db, actor, source_ids, visible_people, changes, checked):
    """Whether this person may review every linked draft, including past drafts and those this edit leaves alone.

    `checked` keeps each draft's answer for the whole preview. Drafts come in date order, so a source's projected
    `changes` are final before a later draft asks about it.
    """
    missing = source_ids - checked.keys()
    if missing:
        # A select, unlike an identity-map read, always passes the shared-draft filter.
        workspaces = db.scalars(select(m.Workspace).where(
            m.Workspace.id.in_(missing), m.Workspace.department_id == actor.department_id)).all()
        people = {w.id: {p['person_id'] for row in changes.get(w.id, {}).values() if row for p in row['participants']}
                  for w in workspaces if _may_review(db, actor, w)}
        if people:
            for workspace_id, person_id in db.execute(select(m.Shift.workspace_id, m.Assignment.person_id)
                    .join(m.Assignment, m.Assignment.shift_id == m.Shift.id)
                    .where(m.Shift.workspace_id.in_(people)).distinct()):
                people[workspace_id].add(person_id)
        checked.update({sid: sid in people and people[sid] <= visible_people() for sid in missing})
    return all(checked[sid] for sid in source_ids)


def visible_effects(db, actor, workspace, rows, visible_people, data, context_visible):
    allowed = _may_review(db, actor, workspace) and context_visible()
    people = {p['person_id'] for r in rows for key in ('before_participants', 'after_participants') for p in r[key]}
    visible = visible_people() if allowed else set()
    if allowed and people <= visible and all(
            p['person_id'] in visible for r in data['shifts'] for p in r['participants']):
        directory = data['people']
        return {'date_effect_count': len(rows), 'date_effects': rows,
                'date_people': {pid: directory[pid]['display_name'] for pid in sorted(people) if pid in directory}}
    return {'date_effect_count': len(rows), 'date_effect_counts': dict(Counter(r['action'] for r in rows))}
