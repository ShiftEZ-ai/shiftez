"""Conservative dependency closure; rule applicability stays in the canonical validator."""
from bisect import bisect_left
from datetime import timedelta
from itertools import accumulate
from .time import aware, overlaps, parse_date, zone_info

# The session fields an assignment-only edit may change; any other difference is a session edit.
ASSIGNMENT_FIELDS = frozenset({'participants', 'revision', 'series_modified'})

# Pure per-person rule kinds: one person's edit never couples findings of another person or unrelated sessions.
PURE_PERSON_RULE_KINDS = frozenset({
    'min_rest', 'max_hours', 'max_duties', 'max_consecutive_days',
    'max_consecutive_weekends', 'max_consecutive_duty_days', 'rest_after_duty_run',
    'forbidden_transition', 'travel_buffer', 'restriction', 'block_quota',
    'run_length', 'days_off_run', 'weekend_shape', 'shift_succession', 'weekday_rotation', 'day_pairing_limit',
    'allocation_overtime',
})


def affected_sessions(shifts, changed, *, spans=None):
    """Include simultaneous peers on either side of an edit (cover, supervision and resources)."""
    changed_spans = sorted((aware(row['start']), aware(row['end'])) for row in changed)
    if not changed_spans:
        return set()
    starts, ends = zip(*changed_spans)
    latest_end = list(accumulate(ends, max))
    spans = spans if spans is not None else ((aware(row['start']), aware(row['end']), row['id']) for row in shifts)
    result = set()
    for start, end, sid in spans:
        index = bisect_left(starts, end) - 1
        if index >= 0 and start < latest_end[index]:
            result.add(sid)
    return result


def reason_peers(shifts, changed):
    """Duties on which a typed reason may start or stop counting when `changed` duties gain or lose somebody.

    A reason does not count for cover while its person is booked elsewhere at the same time (validation.DoubleBooked).
    So an edit also changes who covers that person's other duty, and with it any minimum that duty shares."""
    from .assignment_override import has_override_reason
    moved = {}
    for row in changed:
        for p in row.get('participants') or ():
            start, end = p.get('start') or row.get('start'), p.get('end') or row.get('end')
            if start is not None and end is not None:
                moved.setdefault(p['person_id'], []).append((row['id'], aware(start), aware(end)))
    if not moved:
        return []
    peers = []
    for shift in shifts:
        for p in shift.get('participants') or ():
            if p['person_id'] not in moved or not has_override_reason(p):
                continue
            start, end = p.get('start') or shift.get('start'), p.get('end') or shift.get('end')
            if start is not None and end is not None and any(
                sid != shift['id'] and overlaps(a, b, aware(start), aware(end)) for sid, a, b in moved[p['person_id']]
            ):
                peers.append(shift)
                break
    return peers


def assignment_scope(data, before, after):
    people = {p['person_id'] for row in [*before, *after] for p in row['participants']}
    peers = reason_peers(data['shifts'], [*before, *after])
    shifts = affected_sessions(data['shifts'], [*before, *after, *peers]) | {row['id'] for row in after}
    zone = zone_info(data['organisation']['timezone'])
    dates = set()
    for row in [*before, *after]:
        start = aware(row['start']).astimezone(zone).date()
        end = aware(row['end']).astimezone(zone).date()
        dates.update((start + timedelta(days=offset)).isoformat()
                     for offset in range((end - start).days + 1))
    return {'shifts': shifts, 'people': people, 'dates': dates, 'include_resources': True}


def edit_scope(data, before, after, people):
    """What a check that reuses a complete one refreshes when only `people`'s seats changed on these sessions."""
    scope = {**assignment_scope(data, before, after), 'people': people}
    # A leave finding names all of the person's duties during leave, even on other dates.
    leave_people = {row['person_id'] for row in data.get('availability', ()) if row['kind'] == 'approved_leave'} & people
    if leave_people:
        focus = set(data['focus_ids'])
        scope['shifts'].update(row['id'] for row in data['shifts'] if row['id'] in focus
                               and any(p['person_id'] in leave_people for p in row['participants']))
    return scope


def bounded_assignment_scope(data, before, after, *, masks=None):
    """Close an assignment edit over the canonical rule-map reach.

    An unscoped map row is unknown by design.  Returning ``None`` lets the
    caller use its full or asynchronous preview path instead of guessing at
    a safe subset. `masks`: the rota's per-person rule mask store (rule_map).
    """
    scope = assignment_scope(data, before, after)
    try:
        from .rule_map import rule_map
        mapped = rule_map(data, reach_only=True, masks=masks)
        rows = data['shifts']
        focused = set(data.get('focus_ids') or ())
        by_index = {index: row['id'] for index, row in enumerate(rows)
                    if row['id'] in focused}
        ids, people, dates = set(scope['shifts']), set(scope['people']), set(scope['dates'])
        zone = zone_info(data['organisation']['timezone'])
        first = parse_date(str(data['workspace']['starts_on']))
        changed_indexes = {index for index, row in enumerate(rows) if row['id'] in ids}
        changed_days = set()
        for row in [*before, *after]:
            start = aware(row['start']).astimezone(zone).date()
            end = aware(row['end']).astimezone(zone).date()
            changed_days.update((start + timedelta(days=offset) - first).days
                                for offset in range((end - start).days + 1))
        for rule in mapped.get('rules') or ():
            if rule.get('unscoped') or not any(key in rule for key in ('sessions', 'people', 'days')):
                return None
            # Pure per-person rules never couple Person A's edit to Person B's findings or unrelated sessions;
            # evaluate() already loads the edited person's full duty horizon for all personal checks and quotas.
            rule_kinds = rule.get('kinds')
            if rule_kinds is None and 'kind' in rule:
                rule_kinds = (rule['kind'],)
            if rule_kinds and all(kind in PURE_PERSON_RULE_KINDS for kind in rule_kinds):
                continue
            sessions = set(rule.get('sessions') or ())
            reached_people = set(rule.get('people') or {})
            reached_days = set(rule.get('days') or ())
            if not sessions and not reached_people and not reached_days:
                continue
            if not (changed_indexes & sessions or people & reached_people or changed_days & reached_days):
                continue
            ids.update(by_index[index] for index in sessions if index in by_index)
            people.update(reached_people)
            dates.update((first + timedelta(days=index)).isoformat() for index in reached_days)
        # Approved-leave UNAVAILABLE findings list all of the person's shifts during leave.
        leave_people = {row['person_id'] for row in data.get('availability') or ()
                        if row.get('kind') == 'approved_leave'} & people
        if leave_people:
            ids.update(row['id'] for row in rows if row['id'] in focused
                       and any(p['person_id'] in leave_people for p in row.get('participants') or ()))
    except (KeyError, TypeError, ValueError, AssertionError):
        return None
    scope.update(shifts=ids, people=people, dates=dates)
    return scope


def evaluate_assignments(data, scope, *, explain_findings=True, draft_assignment_save=False):
    """The existing trial validator retains all duties and rules, including institutional person windows."""
    from .validation import evaluate, ENGINE_VERSION, check_contracts
    parts = evaluate({**data, '_partial': scope}, explain_findings=explain_findings,
                     draft_assignment_save=draft_assignment_save)
    findings = parts['session_findings'] + parts['person_findings']
    errors = sum(f['severity'] == 'error' for f in findings)
    return {'engine_version': ENGINE_VERSION, 'contracts': check_contracts(),
            'fingerprint': data['fingerprint'], 'scope': 'command_changes',
            'valid': errors == 0, 'error_count': errors,
            'warning_count': sum(f['severity'] == 'warning' for f in findings),
            'findings': findings, 'coverage': parts['coverage'], '_command_scope': scope,
            **({'quota_report': parts['quota_report']} if parts['quota_report'] is not None else {})}
