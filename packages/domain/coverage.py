"""Coverage-place lower bounds, shared by interval, session and rota projections."""

from .time import aware


COVERAGE_CONTRACT = 'cover-places-v2'
PENDING_ASSIGNMENT_COVERAGE = '_pending_assignment_coverage'
COUNTED_SESSIONS = '_counted_sessions'

COVERAGE_PLACE_CODES = frozenset({'COVERAGE_GAP', 'SCOPED_COVERAGE_GAP', 'CAPABILITY_GAP',
                                'DISTINCT_PERSON_GAP', 'SUPERVISION_GAP', 'SUPERVISION_LEVEL', 'OPEN_EXTRA_COVER'})


def coverage_places(row, requirements=()):
    """Strongest minimum and shortage; overlapping requirements can use the same person.

    These are coverage bounds, not a claim about the minimum number of staffing edits.
    Take peaks across intervals in rota_summary, never sum interval or rule deficits.
    """
    if row['status'] in {'cancelled', 'closed'}:
        return dict(places_needed=0, places_filled=0, places_open=0)
    required = row.get('required', int(row['status'] == 'gap'))
    needed = max(required, row.get('places_needed', 0))
    missing = max(0, required - row.get('available_eligible', 0), row.get('places_open', 0))
    for detail in requirements:
        if detail.get('required') is None or detail.get('available') is None:
            continue
        needed = max(needed, detail['required'])
        missing = max(missing, detail['required'] - detail['available'])
    return dict(places_needed=needed, places_filled=needed - missing, places_open=missing)


def replace_session_coverage(rows, refreshed):
    """Replace all intervals of each refreshed session."""
    if not refreshed:
        return rows
    shifts = {row['shift_id'] for row in refreshed}
    return [row for row in rows if row['shift_id'] not in shifts] + refreshed


def counted_sessions(check, input_revision, availability_revision):
    """Sessions an edit counted anew from the rota after the change, while the inputs it counted with still hold.

    Every other session waiting for its check still has its old places: a reader must not show those."""
    held = (check or {}).get(COUNTED_SESSIONS) or {}
    return sorted(held.get('shift_ids') or ()) if held.get('inputs') == [input_revision, availability_revision] else []


def open_while_waiting(rows, waiting, counted):
    """The rows that hold while a check runs: of a changed session only the open places counted after its change."""
    return [row for row in rows if row['shift_id'] not in waiting
            or row['shift_id'] in counted and row.get('places_open', 0) > 0]


def coverage_rows(check):
    """Enrich older retained checks without mutating evidence or inventing missing requirements."""
    from .validation import finding_observations
    by_shift = {}
    for finding in finding_observations(check):
        if finding['code'] in COVERAGE_PLACE_CODES and (finding['severity'] == 'error'
                                                       or finding['code'] == 'OPEN_EXTRA_COVER'):
            by_shift.setdefault(finding.get('shift_id'), []).append(finding)
    result = []
    for row in check.get('coverage', []):
        requirements = []
        for finding in by_shift.get(row['shift_id'], ()):
            if all(x.get('start') and x.get('end') for x in (row, finding)) and not (
                    aware(row['start']) < aware(finding['end']) and aware(finding['start']) < aware(row['end'])):
                continue
            requirements.append(finding.get('detail') or {})
        result.append({**row, **coverage_places(row, requirements)})
    return result


def coverage_sessions(check):
    """Peak places per active session from a normalized check, in first coverage order."""
    from .validation import finding_observations
    sessions = {}
    for row in check.get('coverage', []):
        if row['status'] in {'cancelled', 'closed'}:
            continue
        session = sessions.setdefault(row['shift_id'], {'shift_id': row['shift_id'],
            'places_needed': 0, 'places_open': 0, 'extra_cover_places_open': 0, 'has_gap': False})
        session['places_needed'] = max(session['places_needed'], row['places_needed'])
        session['places_open'] = max(session['places_open'], row['places_open'])
        session['has_gap'] |= row['status'] == 'gap'
    for finding in finding_observations(check):
        session = sessions.get(finding.get('shift_id'))
        if finding['code'] == 'OPEN_EXTRA_COVER' and session is not None:
            detail = finding.get('detail') or {}
            session['extra_cover_places_open'] = max(session['extra_cover_places_open'],
                max(0, detail.get('required', 0) - detail.get('available', 0)))
    for session in sessions.values():
        session['places_filled'] = session['places_needed'] - session['places_open']
    return list(sessions.values())


def planned_places(shift, rows):
    """One duty's staffing as it was planned, for its whole length: the places its stored `rows` need and the people on it.
    Who is available is no part of it, nor is where the check divided the duty. A duty with supervision counts the places
    its type asks for: how many its supervision and its rules need was stored for the people available."""
    from .validation import is_open_extra_cover
    definition = (shift.get('type_snapshot') or {}).get('definition') or {}
    supervised = definition.get('supervision')
    closed = next((row['status'] for row in rows if row['status'] in {'cancelled', 'closed'}), None)
    parts = [(0 if closed else max(row.get('required') or 0, 0 if supervised else row.get('places_needed') or 0),
              row.get('scheduled') or 0) for row in rows]
    needed = max(need for need, _ in parts)
    missing = max(0, *(need - on for need, on in parts))
    planned = max(needed - missing, min(on for _, on in parts))
    return {'shift_id': shift['id'], 'start': shift['start'], 'end': shift['end'], 'required': needed, 'scheduled': planned,
            'available_eligible': planned,  # the name the pages count people by; here the people planned
            'places_needed': needed, 'places_filled': needed - missing, 'places_open': missing,
            'status': closed or ('gap' if missing and not is_open_extra_cover(definition)  # extra cover may stay open
                                 else 'covered' if needed else 'not_staffed')}


def session_supervision_counts(rows):
    """Peak per-session supervision counts across coverage intervals of one session."""
    supervisor_count = trainee_count = pairing_credit = 0
    supervisors = []
    for row in rows:
        if row.get('status') in {'cancelled', 'closed'}:
            continue
        supervisor_count = max(supervisor_count, row.get('supervisor_count', 0))
        trainee_count = max(trainee_count, row.get('trainee_count', 0))
        row_credit = row.get('pairing_credit', 0)
        if row.get('supervisors') and (not supervisors or row_credit >= pairing_credit):
            supervisors = row['supervisors']
        pairing_credit = max(pairing_credit, row_credit)
    return {
        'supervisor_count': supervisor_count,
        'trainee_count': trainee_count,
        'pairing_credit': pairing_credit,
        **({'supervisors': supervisors} if supervisors else {}),
    }


def session_open_places(check, shift_id):
    """Open cover on a session, including a shared pool the session can contribute to."""
    from .validation import finding_observations
    direct = [row['places_open'] for row in coverage_rows(check) if row['shift_id'] == shift_id]
    pooled = [f.get('detail') or {} for f in finding_observations(check)
              if f['code'] == 'SCOPED_COVERAGE_GAP' and f['severity'] == 'error'
              and shift_id in (f.get('detail') or {}).get('affected_shift_ids', [])]
    shared = coverage_places({'status': 'covered', 'required': 0, 'available_eligible': 0}, pooled)
    return max([shared['places_open'], *direct])
