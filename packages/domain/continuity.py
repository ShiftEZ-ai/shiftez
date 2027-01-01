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
    __slots__ = ('absences', 'after', 'before', 'id', 'inactive', 'joined', 'kind', 'left', 'status')

    def __init__(self, change, before, after, stopped=False):
        self.id, self.kind, self.status = change['id'], change['kind'], change['status']
        self.before, self.after, self.inactive = before, after, stopped
        self.left, self.joined = self.before.keys() - self.after.keys(), self.after.keys() - self.before.keys()
        self.absences = change.get('absences') or ()

    def reports(self, person):
        """Whether it was made to say that this person was absent, whatever became of that since."""
        return person in self.left and (self.kind == 'absence' or any(a['person_id'] == person for a in self.absences))

    def proves_absent(self, person, hours):
        """Whether it took this person off the whole duty and a record of their absence for all of it still stands."""
        return (person in self.left and _hours(self.before[person]) == hours
                and any(a['person_id'] == person and not a.get('retracted')
                        and aware(a['start']) <= hours[0] and aware(a['end']) >= hours[1] for a in self.absences))

    def replaces_one(self):
        """Whether it is a published replacement of exactly one person by exactly one other."""
        return (self.status, self.kind, len(self.left), len(self.joined)) == ('published', 'replace', 1, 1)

    def leaves(self, edit, hours):
        """Whether the session, with this change and those before it, is as the edit wants it."""
        cover = self.after.get(edit.covering_id) if edit.covering_id else None
        return (not self.inactive and (edit.action == 'extra' or edit.person_id not in self.after)
                and (edit.action == 'absent' or cover is not None and _hours(cover) == hours))


@dataclass(frozen=True, slots=True)
class _Trail:
    """What the steps of a session say of one edit, read in the order they were made."""
    standing: tuple[_Change, ...]  # those that made what the edit asks for, unless a later one undid it
    since: tuple[_Change, ...]  # from the first that made it, all that move its people


def _steps(was, published, held):
    """The published changes, and a step without an id wherever people came or went between them that none of them tells of:
    a whole new rota was published there."""
    steps, people = [], was
    for change in published:
        steps += _untold(people, change.before), change
        people = change.after
    return [step for step in (*steps, _untold(people, held)) if step]


def _untold(before, after):
    return None if before.keys() == after.keys() else _Change({'id': None, 'kind': None, 'status': 'published'}, before, after)


def _trail(edit, changes, hours):
    person, cover = None if edit.action == 'extra' else edit.person_id, edit.covering_id
    named, standing, since = False, (), []
    holder, path = person, ()  # who has the place of `person` now, and the changes that gave it to them
    untold = [change for change in changes if change.id is None]
    for change in changes:
        moved = change.left | change.joined
        if person not in moved and cover not in moved and holder not in moved:
            continue
        told = change.id is not None
        named = named or told
        made = False
        if edit.action == 'absent':
            standing = (change,) if change.proves_absent(person, hours) else ()
            made = change.reports(person)
        elif edit.action == 'extra':
            standing = (change,) if not change.left and cover in change.joined else ()
        else:
            if person in change.joined:
                holder, path = person, ()
            elif person in change.left or holder in change.left:
                path = (change,) if person in change.left else (*path, change)
                holder = next(iter(change.joined), None) if told else None
            elif holder in change.joined:  # they had left in a way no change tells of, so this is another place
                holder, path = None, ()
            standing = path if holder == cover else ()
            made = person in change.left and cover in change.joined
        if made or standing or since:
            since.append(change)
    if edit.action == 'replace' and not named and len(untold) == 1 and (untold[0].left, untold[0].joined) == ({person}, {cover}):
        standing = tuple(untold)  # no change tells of them, and nobody else ever came or went untold: they are a pair
    if since and since[0].id is None:
        del since[0]  # it may have made it, but nobody decided so: only what came after it counts
    return _Trail(standing, tuple(since))


def _ids(changes):
    return tuple(change.id for change in changes if change.id is not None)


def _changes_by_session(changes):
    found = defaultdict(list)
    for change in changes:
        if change['status'] not in WAITING and change['status'] != 'published':
            continue
        before = {_identity(shift): shift for shift in change['before']}
        for shift in change['after']:
            found[_identity(shift)].append(_Change(change, _people(before[_identity(shift)]), _people(shift), inactive(shift)))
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


def _decide(edit, was, held, place, seat, people, changes, exchanged, timing, explained):
    """(status, code, what changed, the changes it rests on) of a sound row whose session is known. `people`: who was on the
    session and who is, by person. `explained`: who is known to have come for somebody else than this row names."""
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
    trail = _trail(edit, _steps(before, [c for c in changes if c.status == 'published'], after), hours)

    if edit.action == 'absent':  # Gone is not absent: they may have been moved, exchanged or replaced.
        there = seat is None and bool(trail.standing)
    elif edit.action == 'extra':  # Somebody who came while another left may be their cover, unless a change added them.
        there = cover is not None and any(c.kind == 'add' or not left for c in trail.standing)
    else:
        there = cover is not None and seat is None and bool(trail.standing)
    if there and not session_changed and (cover is None or _hours(cover) == hours):
        return 'recorded', 'already_recorded', changed, _ids(trail.standing)
    if held['locked']:
        return 'blocked', 'session_locked', changed, ()
    if waiting := [c for c in changes if c.status in WAITING]:
        mine = _trail(edit, waiting, hours).standing
        asked = edit.action == 'absent' or all(c.kind == CHANGE_KINDS[edit.action] for c in mine)
        if mine and asked and waiting[-1].leaves(edit, hours):  # each was made on top of the one before: the last shows them all
            return 'pending', 'already_pending', changed, tuple(c.id for c in mine)
        return 'decision', 'pending_change', changed, tuple(c.id for c in waiting)
    if session_changed:
        return 'decision', 'session_changed', changed, ()
    if trail.since:  # it was made once: whatever undid it since was decided too, and an old workbook does not undo that
        return 'decision', 'published_change', changed, _ids(trail.since)
    if cover is not None:
        return 'decision', 'covering_joined', changed, ()
    if edit.action != 'extra' and seat is None:
        return 'decision', 'person_left', changed, ()
    if place_changed:
        return 'decision', 'assignment_changed', changed, ()
    if edit.action != 'absent' and joined - explained:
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
    their `before`, `after` and `absences`, in the order they were made. Published ones prove what was recorded; waiting ones
    are never made twice. An absence names its `person_id`, `start` and `end` as they are now, and `retracted` once it was
    taken back: it then proves nothing, but still tells that the change was made."""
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

    def proposal(index, edit, explained=frozenset()):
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
                                                 index in exchanged, timing, explained)
        return Proposal(row=edit.row, reference=edit.reference, action=edit.action, change_kind=CHANGE_KINDS[edit.action],
                        status=status, code=code, timing=timing, source_shift_id=edit.shift_id,
                        source_assignment_id=edit.assignment_id, shift_id=held['id'] if held else None,
                        assignment_id=seat['id'] if seat else None, person_id=edit.person_id, covering_id=edit.covering_id,
                        changed=changed, change_ids=ids, related_rows=related[index])

    proposals = [proposal(index, edit) for index, edit in enumerate(edits)]
    # Whoever a recorded row and its published replacements put in the place of one other person covers nobody else.
    explained, exact = defaultdict(set), {s: {c.id for c in by_session.get(s, ()) if c.replaces_one()} for s in people}
    for session, made in zip(sessions, proposals, strict=True):
        if (made.status, made.action) == ('recorded', 'replace') and made.change_ids and exact[session].issuperset(made.change_ids):
            explained[session].add(made.covering_id)
    return tuple(proposal(index, edits[index], explained[sessions[index]])
                 if (made.code, made.action) == ('people_joined', 'replace') and explained[sessions[index]] else made
                 for index, made in enumerate(proposals))
