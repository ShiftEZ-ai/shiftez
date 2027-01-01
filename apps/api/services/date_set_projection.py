"""Project draft-local effects once, then carry only changed duties into linked checks."""
from collections import Counter

from apps.api.auth import can_read_catalogue
from apps.api.errors import Problem, require
from apps.api.snapshots import DomainSnapshot, snapshot_window
from packages.contracts.schemas import PERMISSIONS
from packages.domain.duty_runs import context_padding
from packages.domain.time import aware
from .opening_dates import (department_calendar_matches, impact_participants, project_opening_dates,
                            restoration_holds, safe_restoration)
from .planning import project_series_dates
from .planning_groups import unrestricted
from .series_selection import omitted_by
from .workspace_access import require_edit


def linked_projection(data, workspace, changes):
    """Use the predecessor's own baseline and projected bookings, including insertions and removals."""
    context = data.get('context_draft')
    if not context or not (delta := changes.get(context['id'])):
        return data
    if window := data.get('quota_context'):
        lo, hi = aware(window['start']), aware(window['end'])
    else:
        lo, hi = snapshot_window(workspace, data['organisation']['timezone'], padding_days=context_padding(data))
    rows = [r for r in data['shifts'] if r['id'] not in delta]
    rows.extend(r for r in delta.values() if r and aware(r['start']) < hi and aware(r['end']) > lo)
    projected = DomainSnapshot(data, read_quality=getattr(data, 'read_quality', None))
    projected.update(shifts=sorted(rows, key=lambda r: (r['start'], r['id'])), context_draft={**context, 'proposed': True})
    if history := data.get('continuity_history'):
        projected['continuity_history'] = [delta.get(r['id'], r) for r in history if delta.get(r['id'], r)]
    return projected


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

    held = restoration_holds(proposed, set(restored))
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
        effects[sid or day] = {**item, 'shift_id': sid}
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


def visible_effects(db, actor, workspace, rows, visible_people, directory):
    if not rows:
        return {}
    allowed = actor.permits(*PERMISSIONS['planning.draft']) and can_read_catalogue(actor, 'people')
    try:
        allowed = allowed and unrestricted(db, actor, require_edit(db, actor, workspace))
    except Problem as error:
        if error.code != 'DRAFT_OWNER_ONLY':
            raise
        allowed = False
    people = {p['person_id'] for r in rows for key in ('before_participants', 'after_participants') for p in r[key]}
    if allowed and people <= visible_people():
        return {'date_effects': rows,
                'date_people': {pid: directory[pid]['display_name'] for pid in sorted(people) if pid in directory}}
    return {'date_effect_counts': dict(Counter(r['action'] for r in rows))}
