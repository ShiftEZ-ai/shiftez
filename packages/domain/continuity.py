"""What each row of a returned rota workbook means for the rota as it is in force now.

Pure: one proposal for every edit, for a person to review. Nothing is changed, approved or agreed to here, and whether
somebody may work a duty is for the checks of the preview and of the change itself.

A session is known by its own identity only, never by its time, place or content: a twin at the same time is another session.
"""
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from packages.contracts.continuity import ContinuityAction, ContinuityStatus, ContinuityTiming

from .participation import depends_on
from .recurrence import inactive
from .time import aware

# The kind of published change that each action asks for (PublicationChangeInput).
CHANGE_KINDS = {'replace': 'replace', 'absent': 'absence', 'extra': 'add'}
WAITING = frozenset({'draft', 'submitted', 'approved'})
# What an edit becomes when nothing else stands in its way. Only a duty that has not begun can take an ordinary change.
CLEAR: dict[ContinuityTiming, tuple[ContinuityStatus, str]] = {
    'future': ('ready', 'ready'), 'in_progress': ('hold', 'in_progress'), 'ended': ('correction', 'historical_correction')}


class Edit(Protocol):
    """A parsed workbook row. Its ids and times are those of the original publication: of the place for `replace` and
    `absent`, and of the session for `extra`, which names no place and nobody on it."""
    @property
    def row(self) -> int: ...
    @property
    def reference(self) -> str: ...
    @property
    def action(self) -> ContinuityAction: ...
    @property
    def shift_id(self) -> str: ...
    @property
    def assignment_id(self) -> str | None: ...
    @property
    def person_id(self) -> str | None: ...
    @property
    def covering_id(self) -> str | None: ...
    @property
    def start(self) -> datetime: ...
    @property
    def end(self) -> datetime: ...


@dataclass(frozen=True, slots=True)
class Proposal:
    row: int
    reference: str
    action: ContinuityAction
    change_kind: str
    status: ContinuityStatus
    code: str
    timing: ContinuityTiming | None
    source_shift_id: str
    source_assignment_id: str | None
    shift_id: str | None  # the session and the place as they are now, where exactly one is known
    assignment_id: str | None
    person_id: str | None
    covering_id: str | None
    changed: tuple[str, ...]  # what is different now from the original publication
    change_ids: tuple[str, ...]  # the waiting or published changes that this status rests on
    related_rows: tuple[int, ...]  # rows to review together, this one included


def _identity(shift):
    return shift.get('lineage_id') or shift['id']


def _people(shift):
    return {p['person_id']: p for p in shift['participants']}


def _hours(part):
    return (aware(part['start']), aware(part['end']),
            tuple((aware(s['start']), aware(s['end'])) for s in part.get('segments') or ()))


def _session_facts(shift):
    return {'duty_type': shift['assignment_type_id'], 'location': shift['location_id'],
            'time': (aware(shift['start']), aware(shift['end'])), 'services': sorted(shift['service_ids'])}


def _place_facts(shift, place):
    return {'hours': _hours(place), 'role': place['participation'], 'overtime': bool(place.get('overtime')),
            'team_lead': bool(place.get('team_lead')), 'supervisor': place.get('supervisor_person_id'),
            'trainees': depends_on(shift['participants'], place)[1]}


def _different(before, after):
    return tuple(key for key, value in before.items() if value != after[key])


def _timing(shift, now) -> ContinuityTiming:
    if aware(shift['end']) <= now:
        return 'ended'
    return 'in_progress' if aware(shift['start']) <= now else 'future'


class _Change:
    """A change of the published rota, by what it does to one session: its ids are those of other copies of the rota."""
    __slots__ = ('after', 'id', 'inactive', 'joined', 'kind', 'left', 'status')

    def __init__(self, change, before, after):
        self.id, self.kind, self.status = change['id'], change['kind'], change['status']
        old, self.after, self.inactive = _people(before), _people(after), inactive(after)
        self.left, self.joined = old.keys() - self.after.keys(), self.after.keys() - old.keys()

    def makes(self, edit, hours):
        out = set() if edit.action == 'extra' else {edit.person_id}
        come = set() if edit.action == 'absent' else {edit.covering_id}
        return self.kind == CHANGE_KINDS[edit.action] and self.left == out and self.joined == come and self.leaves(edit, hours)

    def leaves(self, edit, hours):
        """Whether the session, with this change and those before it, is as the edit wants it."""
        cover = self.after.get(edit.covering_id) if edit.covering_id else None
        return (not self.inactive and (edit.action == 'extra' or edit.person_id not in self.after)
                and (edit.action == 'absent' or cover is not None and _hours(cover) == hours))


def _changes_by_session(changes):
    found = defaultdict(list)
    for change in changes:
        if change['status'] not in WAITING and change['status'] != 'published':
            continue
        before = {_identity(shift): shift for shift in change['before']}
        for shift in change['after']:
            found[_identity(shift)].append(_Change(change, before[_identity(shift)], shift))
    return found


def _groups(edits, sessions):
    """The rows to review together: of one session, and of sessions whose rows exchange two people. Also which rows do so."""
    group_of = {session: session for session in sessions}

    def find(session):
        while group_of[session] != session:
            group_of[session] = session = group_of[group_of[session]]
        return session

    by_pair = defaultdict(list)
    for index, edit in enumerate(edits):
        if edit.action == 'replace' and edit.covering_id and edit.covering_id != edit.person_id:
            by_pair[edit.person_id, edit.covering_id].append(index)
    exchanged = set()
    for (leaves, comes), there in by_pair.items():
        if back := by_pair.get((comes, leaves)):
            exchanged.update(there)
            for index in there:
                group_of[find(sessions[index])] = find(sessions[back[0]])
    rows = defaultdict(list)
    for edit, session in zip(edits, sessions, strict=True):
        rows[find(session)].append(edit.row)
    shared = {group: tuple(members) for group, members in rows.items()}
    return [shared[find(session)] for session in sessions], exchanged


def _clashes(edits, sessions, known):
    """Row index -> why it cannot stand beside another row: a copy of an earlier one, or rows that contradict each other."""
    first, found = {}, {}
    by_place, by_cover = defaultdict(list), defaultdict(list)
    for index, edit in enumerate(edits):
        if index not in known:
            continue
        session = sessions[index]
        place = None if edit.action == 'extra' else edit.assignment_id
        if first.setdefault((session, place, edit.action, edit.covering_id), index) != index:
            found[index] = 'duplicate', 'duplicate_row'
            continue
        if place:
            by_place[session, place].append(index)
        if edit.covering_id:
            by_cover[session, edit.covering_id].append(index)
    for rows in (*by_place.values(), *by_cover.values()):
        if len(rows) > 1:
            found.update(dict.fromkeys(rows, ('decision', 'contradictory_rows')))
    return found


def _source_place(edit, shift, places):
    """(whether the row is one of the original publication, the place it names)."""
    if shift is None:
        return False, None
    if edit.action == 'extra':
        place, sound = None, edit.assignment_id is None and edit.person_id is None
    else:
        place = places.get((shift['id'], edit.assignment_id))
        sound = place is not None and place['person_id'] == edit.person_id
    written = place or shift
    return sound and (aware(edit.start), aware(edit.end)) == (aware(written['start']), aware(written['end'])), place


def _row_problem(edit, was, place, people):
    if place and _hours(place) != _hours({'start': was['start'], 'end': was['end']}):
        return 'partial_duty'  # a workbook cannot say which of the hours change hands
    if edit.action == 'absent':
        return 'covering_not_allowed' if edit.covering_id else None
    if not edit.covering_id:
        return 'covering_required'
    return 'covering_already_assigned' if edit.covering_id in people else None


def _decide(edit, was, held, place, seat, people, changes, exchanged, timing):
    """(status, code, what changed, the changes it rests on) of a sound row whose session is known. `people`: who was on the
    session and who is, by person."""
    before, after = people
    left, joined = before.keys() - after.keys(), after.keys() - before.keys()
    cover = after.get(edit.covering_id) if edit.covering_id else None
    hours = _hours({'start': was['start'], 'end': was['end']})
    session_changed = _different(_session_facts(was), _session_facts(held))
    changed = session_changed
    if place and seat:
        changed += _different(_place_facts(was, place), _place_facts(held, seat))
    place_changed = len(changed) > len(session_changed)
    if left or joined:
        changed += ('people',)
    if inactive(held):
        return 'blocked', 'session_cancelled', changed, ()
    made = [c for c in changes if c.makes(edit, hours)]
    published = tuple(c.id for c in made if c.status == 'published')

    if edit.action == 'extra':
        # Somebody who came in place of another is not an extra person, unless a published change says so.
        there = cover is not None and (bool(published) or len(joined) > len(left))
    elif edit.action == 'replace':
        there = cover is not None and seat is None
    else:  # Gone is not absent: they may have been moved, exchanged or replaced.
        there = seat is None and bool(published)
    if there and not session_changed and (cover is None or _hours(cover) == hours):
        return 'recorded', 'already_recorded', changed, published
    if held['locked']:
        return 'blocked', 'session_locked', changed, ()
    if waiting := [c for c in changes if c.status in WAITING]:
        mine = tuple(c.id for c in made if c.status in WAITING)
        if mine and waiting[-1].leaves(edit, hours):  # each was made on top of the one before, so the last one shows them all
            return 'pending', 'already_pending', changed, mine
        return 'decision', 'pending_change', changed, tuple(c.id for c in waiting)
    if session_changed:
        return 'decision', 'session_changed', changed, ()
    if cover is not None:
        return 'decision', 'covering_joined', changed, ()
    if edit.action != 'extra' and seat is None:
        return 'decision', 'person_left', changed, ()
    if place_changed:
        return 'decision', 'assignment_changed', changed, ()
    if edit.action != 'absent' and joined:
        return 'decision', 'people_joined', changed, ()  # the place may be covered already
    if exchanged:
        return 'decision', 'swap_unconfirmed', changed, ()  # a swap needs the word of both people
    if edit.action != 'extra' and depends_on(held['participants'], seat)[1]:
        return 'decision', 'handover_required', changed, ()
    return *CLEAR[timing], changed, ()


def reconcile(source_shifts: Iterable[Mapping[str, Any]], current_shifts: Iterable[Mapping[str, Any]], edits: Iterable[Edit],
              changes: Iterable[Mapping[str, Any]] = (), *, now: datetime) -> tuple[Proposal, ...]:
    """One proposal for each edit, in their order.

    `source_shifts`: the sessions of the publication that the workbook was made from, which the caller read and authorised.
    `current_shifts`: the sessions in force now. `changes`: the change lists from that publication to the current one, with
    their `before` and `after`. Published ones prove what was recorded; waiting ones are never made twice."""
    if now.tzinfo is None:
        raise ValueError('now must name its time zone')
    edits, now = tuple(edits), aware(now)
    source, copies, places = {}, defaultdict(int), {}
    for shift in source_shifts:
        source[shift['id']] = shift
        copies[_identity(shift)] += 1
        places.update(((shift['id'], p['id']), p) for p in shift['participants'])
    current = defaultdict(list)
    for shift in current_shifts:
        current[_identity(shift)].append(shift)
    by_session = _changes_by_session(changes)
    sessions = [_identity(source[edit.shift_id]) if edit.shift_id in source else edit.shift_id for edit in edits]
    read = [_source_place(edit, source.get(edit.shift_id), places) for edit in edits]
    clashes = _clashes(edits, sessions, {index for index, (sound, _) in enumerate(read) if sound})
    related, exchanged = _groups(edits, sessions)
    people = {}  # of each session that a row names: read once, however many rows name it

    def proposal(index, edit):
        was, session, (sound, place) = source.get(edit.shift_id), sessions[index], read[index]
        rows = current.get(session, [])
        held = rows[0] if sound and len(rows) == 1 and copies[session] == 1 else None
        if held is not None and session not in people:
            people[session] = _people(was), _people(held)
        seat = people[session][1].get(place['person_id']) if held is not None and place else None
        timing = _timing(held or was, now) if was else None
        changed, ids = (), ()
        if not sound:
            status, code = 'blocked', 'source_mismatch'
        elif index in clashes:
            status, code = clashes[index]
        elif problem := _row_problem(edit, was, place, {p['person_id'] for p in was['participants']} if held is None else people[session][0]):
            status, code = 'blocked', problem
        elif not rows:
            status, code = 'blocked', 'session_missing'
        elif held is None:
            status, code = 'decision', 'session_ambiguous'
        else:
            status, code, changed, ids = _decide(edit, was, held, place, seat, people[session], by_session.get(session, ()),
                                                 index in exchanged, timing)
        return Proposal(row=edit.row, reference=edit.reference, action=edit.action, change_kind=CHANGE_KINDS[edit.action],
                        status=status, code=code, timing=timing, source_shift_id=edit.shift_id,
                        source_assignment_id=edit.assignment_id, shift_id=held['id'] if held else None,
                        assignment_id=seat['id'] if seat else None, person_id=edit.person_id, covering_id=edit.covering_id,
                        changed=changed, change_ids=ids, related_rows=related[index])

    return tuple(proposal(index, edit) for index, edit in enumerate(edits))
