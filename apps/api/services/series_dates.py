"""Read-only date-driven changes shared by draft reconciliation and date-set impact."""
from collections import defaultdict
from datetime import date
from types import SimpleNamespace
from uuid import NAMESPACE_URL, uuid5

from packages.domain.date_sets import prepare_date_sets
from packages.domain.recurrence import (inactive, occurrence_participants, occurrence_snapshot, series_date_effect,
                                        series_date_sets, series_definition, stored_series_definition,
                                        template_bookings, usual_assignee_fixed, with_series_state)
from packages.domain.time import aware
from packages.domain.validation import index_person_rows
from .opening_dates import captured_type, project_opening_dates as project_opening_dates
from .series_protection import participant_exceptions, participant_holds


def _protected(row):
    """Unknown provenance, an edited generated seat or an external decision is never a default."""
    if row.get('locked'):
        return 'ASSIGNMENT_LOCKED'
    if any(seat.get('fixed') or usual_assignee_fixed(row, seat['person_id']) for seat in row['participants']):
        return 'ASSIGNMENT_FIXED'
    if (row.get('series_modified') or inactive(row) or row.get('capacity_slot_closures')
            or row.get('series_state_frozen') or not row.get('series_snapshot')):
        return 'SERIES_MODIFIED'
    prior = series_definition(row)
    for seat in row['participants']:
        if (seat.get('source') != 'recurring' or seat['person_id'] not in prior.get('default_person_ids', ())
                or seat.get('participation') != 'staff' or seat.get('override_reason') or seat.get('overtime')
                or seat.get('supervisor_person_id') or seat.get('team_lead') or seat.get('segments')
                or any(aware(seat[key]) != aware(row[key]) for key in ('start', 'end'))):
            return 'SERIES_MODIFIED'
    return None


def saved_dates(series, rows):
    """Never derive a missing day from a start time or apply a new template revision as a date edit."""
    saved, conflicts = {}, []
    for row in rows:
        if not row.get('occurrence_on') or row.get('series_revision') is None:
            code = 'SERIES_LINEAGE_UNKNOWN'
        elif row['series_revision'] != series['revision']:
            code = 'SERIES_CHANGED'
        else:
            saved[date.fromisoformat(row['occurrence_on'])] = row
            continue
        conflicts.append({'series_id': series['id'], 'shift_id': row['id'],
                          'occurrence_on': row.get('occurrence_on'), 'code': code})
    return saved, conflicts


def changed_dates(series, saved, planned, *, data, exceptions):
    """Compute the minimal change keyed by the stable series-local day."""
    conflicts, changed = [], {}
    workspace = data['workspace']
    approved = workspace.get('base_publication_id') or workspace.get('accepted_issues') or data.get('_opening_approved')
    for day in sorted(saved.keys() | planned.keys()):
        row, occurrence = saved.get(day), planned.get(day)
        reasons = {'APPROVAL'} if approved else set()
        if row:
            if (occurrence and bool((row.get('series_snapshot') or {}).get('defaults_suspended'))
                    == bool(occurrence.get('defaults_suspended'))):
                continue
            if code := _protected(row):
                reasons.add(code)
            else:
                reasons.update(participant_holds(data, row, exceptions))
        if reasons:
            conflicts.extend({'series_id': series['id'], 'shift_id': row['id'] if row else None,
                              'occurrence_on': day.isoformat(), 'code': reason} for reason in sorted(reasons))
            continue
        changed[day] = occurrence
    return changed, conflicts


def date_placements(data, plans):
    """One booking pass across affected series. Free every released seat before restoring any."""
    removed = {saved[day]['id'] for _, saved, changed in plans for day in changed if day in saved}
    remaining = [row for row in data['shifts'] if row['id'] not in removed]
    context = {**data, 'shifts': remaining, '_person_rows': index_person_rows(data)}
    until = max((o['end'] for _, _, changed in plans for o in changed.values() if o), default=None)
    bookings = template_bookings(context, until=until)
    by_series = {}
    for series, _, changed in plans:
        definition = stored_series_definition(series['definition'])
        placements = {}
        for day, occurrence in changed.items():
            if occurrence:
                people, skipped = occurrence_participants(definition, occurrence, context, bookings)
                placements[day] = people, skipped
                for person in people:
                    bookings.setdefault(person.person_id, []).append((None, person.start, person.end))
        by_series[series['id']] = placements
    return by_series


def project_series_dates(data, previous_date_sets, set_id, *, can_restore=None):
    """Project changed draft dates. Each restoration needs proof of omission by this set and series revision."""
    from .planning import series_occurrences

    workspace = data['workspace']
    if workspace['status'] != 'draft':
        return data, []
    focus = set(data['focus_ids'])
    grouped = defaultdict(list)
    for row in data['shifts']:
        if row['id'] in focus and row.get('series_id'):
            grouped[row['series_id']].append(row)
    old = {'date_sets': previous_date_sets, 'workspace': workspace}
    current = {'date_sets': data['date_sets'], 'workspace': workspace}
    for calendar in (old, current):
        calendar['_date_set_cache'] = prepare_date_sets(calendar)
    conflicts, plans = [], []
    exceptions = participant_exceptions(data)
    for series in data['recurring_series']:
        if (not series['active'] or set_id not in series_date_sets(series['definition'])
                or series['department_id'] != workspace['department_id']):
            continue
        saved, held = saved_dates(series, grouped[series['id']])
        if held:
            conflicts.extend(held)
            continue
        captured_type(data, series)
        definition = stored_series_definition(series['definition'])
        first = max(workspace['starts_on'], series['starts_on'])
        last = min(workspace['ends_on'], series['ends_on'] or workspace['ends_on'])
        rows = series_occurrences(data, SimpleNamespace(**series), definition, date.fromisoformat(first), date.fromisoformat(last))
        planned = {o['occurrence_on']: o for o in rows}
        affected = set()
        for day in sorted(saved.keys() | planned.keys()):
            prior = series_date_effect(old, series['definition'], day)
            if prior == series_date_effect(current, series['definition'], day):
                continue
            if day not in saved:
                # Other saved dates do not prove this day was selected or rule-omitted.
                if prior != 'omit':
                    continue
                if can_restore is None or can_restore(data, series, day, set_id) is not True:
                    conflicts.append({'series_id': series['id'], 'shift_id': None,
                                      'occurrence_on': day.isoformat(), 'code': 'SERIES_LINEAGE_UNKNOWN'})
                    continue
            affected.add(day)
        saved = {day: row for day, row in saved.items() if day in affected}
        planned = {day: row for day, row in planned.items() if day in affected}
        changed, held = changed_dates(series, saved, planned, data=data, exceptions=exceptions)
        conflicts.extend(held)
        if changed:
            plans.append((series, saved, changed))
    return project_date_plans(data, plans), conflicts


def project_date_plans(data, plans):
    """Place all proposed sessions together with deterministic preview-only identities."""
    if not plans:
        return data
    workspace = data['workspace']
    omitted, proposed = set(), []
    by_series = date_placements(data, plans)
    for series, saved, changed in plans:
        placements = by_series[series['id']]
        definition = series['definition']
        typ = data['types'][series['assignment_type_id']]
        for day, occurrence in changed.items():
            previous = saved.get(day)
            if previous:
                omitted.add(previous['id'])
            if not occurrence:
                continue
            # Deterministic preview-only identities, never persisted or used for a write.
            sid = previous['id'] if previous else str(uuid5(NAMESPACE_URL, f"{workspace['id']}/{series['id']}/{day}"))
            people, skipped = placements[day]
            proposed.append({**(previous or {}), 'id': sid, 'workspace_id': workspace['id'],
                'series_id': series['id'], 'series_revision': series['revision'], 'series_modified': False,
                'series_snapshot': occurrence_snapshot(series, occurrence), 'occurrence_on': day.isoformat(),
                'assignment_type_id': typ['id'], 'type_snapshot': typ, 'type_revision': typ['revision'],
                'location_id': series['location_id'], 'attributes': definition.get('attributes', {}), 'service_ids': definition.get('service_ids', []),
                'start': occurrence['start'].isoformat(), 'end': occurrence['end'].isoformat(),
                'cancelled': False, 'locked': False, 'template_skipped': skipped,
                'participants': [{**p.model_dump(mode='json'), 'id': str(uuid5(NAMESPACE_URL, sid + p.person_id)),
                                  'shift_id': sid, 'source': 'recurring'} for p in people]})
    rows = [r for r in data['shifts'] if r['id'] not in omitted] + proposed
    return with_series_state({**data, 'shifts': sorted(rows, key=lambda r: (r['start'], r['id'])),
        'focus_ids': [sid for sid in data['focus_ids'] if sid not in omitted] + [r['id'] for r in proposed]})
