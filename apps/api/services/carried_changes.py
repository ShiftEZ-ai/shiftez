"""Waiting changes of a published rota when another change of that rota is published first.

A waiting change carries what it changes (who goes, who comes, what closes), never the whole session it was made on. It is
applied to the session as it is published now. When what it changes is no longer there, or changed meanwhile, it ends with a
reason, and its author is told: nothing published is taken back, and no change is lost without a word."""
from functools import cache
from types import SimpleNamespace

from apps.api import models as m
from apps.api.errors import Problem
from packages.contracts import schemas as s
from packages.domain.time import aware

from . import schedule, swaps
from .common import history, outbox
from .planning_preparation import command_id
from .published_changes import _duty_changed, came_as, changed_sessions, comers, slot

WAITING = frozenset({'draft', 'submitted', 'approved'})
# Why a change ended, as the list and the notice say it.
ENDINGS = {
    'removed': 'This session is no longer on the rota',
    'closed': 'This session was closed',
    'locked': 'This session was locked',
    'moved': 'This session has another time, place, clinic or duty type now',
    'person_left': 'The person it changes is no longer on this session',
    'person_changed': 'The hours or role of the person it changes are different now',
    'supervisor_left': 'Who was to supervise the trainee is no longer on this session',
    'supervisor_unable': 'Who was to supervise the trainee can no longer do that there',
    'role_changed': 'The person to be supervised is no trainee there now, so nobody can be named to supervise them',
    'handover_changed': 'Who leads this session, whom somebody supervises there or who was to take over is different now',
    'handover_open': 'It does not say who takes over the lead or the trainees. Make the change again to name them',
    'person_joined': 'The person it adds is on this session already',
    'session_changed': 'This session changed since you prepared the closing',
    'correction_changed': 'This duty changed. Confirm who worked it against the new published rota',
    'edited': 'It was edited after it was reopened. The edited draft is under Archived rotas',
    'together': 'Another change to the same session ended',
}

# Why a sent draft was archived when none of its changes goes on, as the archived rota says it.
NOTHING_KEPT = 'Every change in this draft was taken back before'


def waiting(row, published_workspace_id):
    """Changes that another publication of their rota overtakes: not sent, returned, in review or approved."""
    return [c for c in row.changes if c['status'] in WAITING
            and (c['status'] == 'draft' or c['workspace_id'] != published_workspace_id)] if row else []


def _lineage(row):
    return row.get('lineage_id') or row['id']


def _same(before, after):
    """(before, after) of each session that is in both, by its own identity. Never by its time, place or content: a twin, or
    a new session in the same place, is not the one that is gone."""
    later = {_lineage(row): row for row in after}
    return [(row, later[_lineage(row)]) for row in before if _lineage(row) in later]


def _written(row):
    return swaps.semantic_content([row]), row.get('cancellation_reason')


def _reasons(row):
    return {(p['person_id'], p['override_reason']) for p in row['participants'] if p.get('override_reason')}


def edited_since_sent(changes, issued, draft):
    """The `changes` a draft was sent with, as that reopened draft holds them now: change id -> its sessions (before, after),
    for the edited ones. One that was undone since still stands in the draft: it is no edit, and it does not go on.

    The list keeps a change as it was sent. A draft can be reopened and edited by hand; what was typed there stands in no
    change. An edit to a session that none of them changed, or a session added or removed, ends all of them, and the first
    one shows it."""
    first = {_lineage(row): row for row in issued}
    held = {**first, **{_lineage(row): row for change in changes for row in change['after']}}
    now = {_lineage(row): row for row in draft}
    # A reason that is gone was cleared by the reopening; only one typed since is an edit.
    edited = {ident for ident in held.keys() | now.keys() if ident not in held or ident not in now
              or _written(held[ident]) != _written(now[ident]) or _reasons(now[ident]) - _reasons(held[ident])}
    kept = [change for change in changes if change['status'] != 'withdrawn']
    touched = {change['id']: {_lineage(row) for row in change['after']} for change in kept}
    others = sorted(edited - set().union(*touched.values()))

    def left(row):
        ident = _lineage(row)
        return {**now[ident], 'id': row['id']} if ident in now else {**row, 'participants': []}

    result = {change['id']: (change['before'], [left(row) for row in change['after']])
              for change in kept if others or touched[change['id']] & edited}
    if others:
        before, after = result[kept[0]['id']]
        result[kept[0]['id']] = ([*before, *(first[ident] for ident in others if ident in first)],
                                    [*after, *(left(first.get(ident) or now[ident]) for ident in others)])
    return result


def sent_with(db, row, draft_id):
    """The changes that a draft was sent with, for `edited_since_sent`. One of them that was sent again without the others, or
    taken back into the list first, names another draft now, but this one still holds it: like one that was undone, it is no
    edit."""
    from .published_changes import list_history
    listed = [c for c in row.changes if not c.get('ended')]
    held = {c['id'] for c in listed if c['workspace_id'] == draft_id}
    if any(c['workspace_id'] != draft_id and c.get('submitted_session_ids') for c in listed):
        held |= {c['id'] for c in list_history(db, row) if c['workspace_id'] == draft_id}
    return [c if c['workspace_id'] == draft_id else {**c, 'status': 'withdrawn'} for c in listed if c['id'] in held]


def _leaves(change):
    """(session, place) of everybody the change takes from where they are."""
    return [(change[shift], change[place]) for shift, place in
            (('shift_id', 'assignment_id'), ('target_shift_id', 'target_assignment_id'))
            if change['kind'] in {'replace', 'absence', 'move', 'swap'} and change.get(place)]


def _sessions(change):
    return [ident for ident in (change['shift_id'], change.get('target_shift_id')) if ident]


def _place(p):
    """What a person does on a session. Their supervisor is left out: it follows a replacement of the supervisor."""
    return (p['person_id'], aware(p['start']), aware(p['end']), p['participation'], p['overtime'], p.get('team_lead', False),
            [(aware(part['start']), aware(part['end'])) for part in p.get('segments') or []])


def _ending(change, matched):
    """Why this change no longer applies, or None. `matched`: issued session id -> (as it was issued, as it is now)."""
    for ident in _sessions(change):
        old, new = matched.get(ident, (None, None))
        if new is None:
            return 'removed'
        if any(new.get(key) and not old.get(key) for key in ('cancelled', 'closed')):
            return 'closed'
        if new['locked'] and not old['locked']:
            return 'locked'
        if slot(old) != slot(new):
            return 'moved'
        if change.get('correction_kind') and _duty_changed(old, new):
            return 'correction_changed'
        if change['kind'] == 'cancel' and _duty_changed(old, new):
            # Closing frees everybody on the session, so it stands only for the session its author saw.
            return 'session_changed'
    for ident, place in _leaves(change):
        old, new = matched[ident]
        was = next((p for p in old['participants'] if p['id'] == place), None)
        now = next((p for p in new['participants'] if was and p['person_id'] == was['person_id']), None)
        if now is None:
            return 'person_left'
        if change.get('correction_kind') and now.get('fixed', True):
            return 'locked'
        if _place(was) != _place(now):
            return 'person_changed'
    if change['kind'] == 'supervise':
        was, now = (next((p for p in row['participants'] if p['person_id'] == change['person_id']), None)
                    for row in matched[change['shift_id']])
        # Not there as it was issued: an earlier change of the list brings them, and goes on or ends with this one.
        if was and now is None:
            return 'person_left'
        if was and _place(was) != _place(now):
            return 'person_changed'
        if was and was['supervisor_person_id'] != now['supervisor_person_id']:
            return 'handover_changed'
    for ident, person in _joins(change, matched):
        old, new = ({p['person_id'] for p in row['participants']} for row in matched[ident])
        if person in new - old:
            return 'person_joined'
    return None


def _joins(change, matched):
    """(session, person) of everybody the change puts on a session."""
    kind, source, target = change['kind'], change['shift_id'], change.get('target_shift_id')
    if kind in {'replace', 'add'}:
        return [(source, change['person_id'])]
    people = [next(p['person_id'] for p in matched[ident][0]['participants'] if p['id'] == place)
              for ident, place in _leaves(change)] if kind in {'move', 'swap'} else []
    return [(target, people[0]), *((source, person) for person in people[1:])] if people else []


def _together(changes, ended):
    """Changes to one session are sent, undone and carried together, so they also end together: the cover for an absence never
    stays behind as a second person."""
    ended = dict(ended)
    while True:
        sessions = {ident for c in changes if c['id'] in ended for ident in _sessions(c)}
        more = {c['id']: 'together' for c in changes if c['id'] not in ended and sessions & set(_sessions(c))}
        if not more:
            return ended
        ended.update(more)


def _named_supervisor(change, matched):
    """Whom the planner chose to supervise the person who comes: the one the change holds, unless that one only came along with
    the place. A choice of the very person the place had is known by the name in the change."""
    if change['kind'] == 'supervise':
        return change['supervisor_person_id']
    if change['kind'] not in {'replace', 'add'}:
        return None
    old = matched[change['shift_id']][0]
    leaves = next((p['person_id'] for p in old['participants'] if p['id'] == change.get('assignment_id')), None)
    had, holds = (next((p.get('supervisor_person_id') for row in change[side] if _lineage(row) == _lineage(old)
                        for p in row['participants'] if p['person_id'] == person), None)
                  for side, person in (('before', leaves), ('after', change['person_id'])))
    return holds if holds != had else change.get('supervisor_person_id')


def _names(db, actor, workspace, rows, facts):
    """Who supervises the trainees that a carried swap or move brings, or a trainee who stays and gets another supervisor,
    as a new change names them on the successor's `rows`.

    Whom the planner chose stays while they may do it, else the change ends. Where nobody was chosen, the only one who may is
    named; where several may, nobody is, and the planner chooses before it is sent. No question and no refusal here ever
    stops the publication that the change is carried by."""
    from packages.domain.validation import role_on_duty
    from .supervisor_options import name_supervisors

    def name(change, before, after, current):
        chosen, came = change.get('supervisors') or {}, comers(before, after)
        if change['kind'] == 'supervise':
            chosen, came = {change['person_id']: change['supervisor_person_id']}, [(after[0]['id'], change['person_id'])]
        now = {row['id']: row for row in [*current.values(), *after]}
        try:
            return name_supervisors(db, actor, workspace, {'shifts': [now.get(row['id'], row) for row in rows]}, came, chosen, ask=False)
        except Problem:
            shifts = {row['id']: row for row in after}
            duties = {row['id']: {p['person_id']: p for p in row['participants']} for row in after}

            def trainee(ident, person):  # by the rank of that day too, whether or not a label came with the place
                return role_on_duty(facts(), shifts[ident], duties[ident][person]) == 'trainee'
            for ident, person in came:
                if person in chosen and not trainee(ident, person):
                    return 'role_changed'
                if person in chosen and chosen[person] not in duties[ident]:
                    return 'supervisor_left'
            return 'supervisor_unable' if chosen else [person for ident, person in came if trainee(ident, person)
                                                       and not duties[ident][person]['supervisor_person_id']]
    return name


def _apply(db, change, matched, current, facts, name):
    """Make the change on `current` (issued session id -> the successor's row), by the code that makes a new one: its before
    and after and whose supervisor is still to be chosen, or why it cannot be made there."""
    idents, seats = _sessions(change), []
    before = [current[ident] for ident in idents]
    for ident, place in _leaves(change):
        person = next(p['person_id'] for p in matched[ident][0]['participants'] if p['id'] == place)
        seat = next((p for p in current[ident]['participants'] if p['person_id'] == person), None)
        if seat is None:
            return 'person_left'
        seats.append(seat['id'])
    if change['kind'] == 'supervise' and change['person_id'] not in {p['person_id'] for p in before[0]['participants']}:
        return 'person_left'
    supervisor = _named_supervisor(change, matched)
    made = SimpleNamespace(kind=change['kind'], person_id=change.get('person_id'), reason=change.get('reason'),
                           supervisor_person_id=supervisor, handover=s.DutyHandover.model_validate(change['handover'])
                           if change.get('handover') else None)
    # Placed by who made the change, when they made it.
    origin = {'source': 'swap' if change['kind'] == 'swap' else 'manual', 'source_run_id': None,
              'source_actor_id': change['actor_id'], 'source_at': change.get('created_at'), 'override_reason': None}
    try:
        after = changed_sessions(db, made, before, seats,
                                 facts() if change['kind'] in {'replace', 'add', 'move', 'swap'} or made.handover else None, origin)
    except Problem as problem:
        if problem.code == 'DUPLICATE_PARTICIPATION':
            return 'person_joined'
        if problem.code in {'HANDOVER_REQUIRED', 'HANDOVER_INVALID'}:
            return 'handover_changed' if made.handover else 'handover_open'
        if problem.code != 'SUPERVISOR_SELECTION_INVALID':
            raise
        there = {p['person_id'] for p in before[0]['participants'] if p['id'] not in seats}
        return 'role_changed' if supervisor in there else 'supervisor_left'
    unnamed = name(change, before, after, current) if name and change['kind'] in {'move', 'swap', 'supervise'} else []
    if isinstance(unnamed, str):
        return unnamed
    current.update(zip(idents, after))
    return before, after, unnamed


def _now(row):
    return {'id': row['id'], 'start': row['start'], 'end': row['end'], 'person_ids': [p['person_id'] for p in row['participants']]}


def carry(db, changes, previous, published, rows, facts, name=None, *, sent=frozenset(), edited=frozenset()):
    """(changes that go on, changes that ended) for the successor whose copied sessions are `rows`. `sent` and `edited`:
    ids of the changes that were sent for approval, and of those edited by hand since. `facts()`: the checked inputs, as a
    new change reads them. `name`: see `_names`."""
    matched = {old['id']: (old, new) for old, new in _same(previous, published)}
    copies = {new['id']: row for new, row in _same(published, rows)}
    matched = {ident: pair for ident, pair in matched.items() if pair[1]['id'] in copies}
    ended = {c['id']: code for c in changes if (code := 'edited' if c['id'] in edited else _ending(c, matched))}
    while True:
        ended, applied, refused = _together(changes, ended), {}, None
        current = {ident: copies[new['id']] for ident, (_, new) in matched.items()}
        for change in changes:
            if change['id'] in ended:
                continue
            made = _apply(db, change, matched, current, facts, name)
            if isinstance(made, str):
                refused = change['id'], made
                break
            applied[change['id']] = made
        if refused is None:
            break
        ended[refused[0]] = refused[1]  # and whatever rests on the same session: once more without them
    going, over = [], []
    for change in changes:
        pairs_of = [matched.get(ident) for ident in _sessions(change)]
        now = {ident: matched[ident][1]['id'] for ident in _sessions(change) if ident in matched}
        rebound = {key: now[change[key]] for key in ('shift_id', 'target_shift_id') if change.get(key) in now}
        if change['id'] in ended:
            code = ended[change['id']]
            over.append({**change, **rebound, 'status': 'withdrawn', 'ended': {
                'code': code, 'message': ENDINGS[code], 'at': m.now().isoformat(),
                'sessions': [_now(new) for _, new in filter(None, pairs_of)]}})
            continue
        for key, (ident, place) in zip(('assignment_id', 'target_assignment_id'), _leaves(change)):
            old, new = matched[ident]
            person = next(p['person_id'] for p in old['participants'] if p['id'] == place)
            rebound[key] = next(p['id'] for p in new['participants'] if p['person_id'] == person)
        before, after, unnamed = applied[change['id']]
        going.append({**change, **rebound, 'status': 'draft', 'before': before, 'after': after, 'supervisors_open': unnamed,
                      'roles': came_as(after),
                      'session_changed': bool(change.get('session_changed')) or any(_duty_changed(*pair) for pair in pairs_of),
                      'send_again': bool(change.get('send_again')) or change['id'] in sent})
    return going, over


def set_aside(db, actor, workspace, reason):
    """A copy of the rota that was made for changes which now stand in the successor's list."""
    from .planning import _archive_state
    from .workspace_access import access_record
    if workspace is None or workspace.archived_at is not None:
        return
    workspace.archive_state = _archive_state(workspace, access_record(db, workspace))
    workspace.archived_at, workspace.archived_by = m.now(), actor.identity_id
    workspace.archive_reason = reason
    workspace.revision += 1


def leave_taken_back(db, actor, row, published):
    """What Undo took back is off the list before the others are carried, also where an older version sent it again with its
    reopened draft. A sent draft with nothing else in it is archived and says so: nobody has to approve it any more."""
    from . import published_changes
    changes, undone = waiting(row, published.id), published_changes.taken_back(db, row)
    sent = sorted({c['workspace_id'] for c in changes} - {row.workspace_id})
    for ident in sent:
        undone = undone | published_changes.taken_back(db, row, db.get(m.Workspace, ident))
    gone = {c['id'] for c in changes if c['id'] in undone
            and (undone[c['id']] == row.id or not published_changes.rested_on(changes, c['id'], undone))}
    if gone:
        row.changes = [{**c, 'status': 'withdrawn', 'return_note': None} if c['id'] in gone else c for c in row.changes]
        going = {c['workspace_id'] for c in changes if c['id'] not in gone}
        for ident in sent:
            if ident not in going:
                set_aside(db, actor, db.get(m.Workspace, ident), NOTHING_KEPT)


def continue_waiting(db, actor, workspace, publication, row, reason):
    """Carry the waiting changes of the superseded publication to `publication`, in the same transaction."""
    from . import planning, published_changes
    changes = waiting(row, workspace.id)
    if changes:
        from apps.api.snapshots import domain_snapshot, project_series_shifts, workspace_shifts
        successor = published_changes.new_workspace(db, actor, publication)
        previous = db.get(m.Publication, publication.supersedes_id)
        # A reopened change is a draft again, but it still has the copy of the rota that it was sent with.
        candidates = sorted({c['workspace_id'] for c in changes} - {row.workspace_id})
        sent = {c['id'] for c in changes if c['workspace_id'] in candidates}
        edited, editors = {}, {}
        for ident in candidates:
            own = edited_since_sent(sent_with(db, row, ident), schedule.in_force_snapshot(db, previous)['shifts'], workspace_shifts(db, ident))
            edited.update(own)
            editors.update(dict.fromkeys(own, db.get(m.Workspace, ident).last_edited_by))
        # The list shows an edited change as its planner left it.
        changes = [{**c, **dict(zip(('before', 'after'), edited.get(c['id'], ())))} for c in changes]
        rows = workspace_shifts(db, successor.id)
        facts = cache(lambda: domain_snapshot(db, successor))
        going, over = carry(db, changes, previous.snapshot['shifts'], publication.snapshot['shifts'],
                            rows, facts, _names(db, actor, successor, rows, facts),
                            sent=sent, edited=edited.keys())
        today = {_lineage(row): row for row in publication.snapshot['shifts']}
        for change in over:
            if change['id'] in edited:
                # Beside every session of the edited change, who is on it now.
                change['ended']['sessions'] = [_now(today[ident]) for ident in map(_lineage, change['after']) if ident in today]
        latest = {sh['id']: sh for change in going for sh in change['after']}
        published_changes.restore_rows(db, actor, successor, list(latest.values()))
        origin = {'workspace_id': successor.id, 'urgency': None, 'submitted_at': None, 'return_note': None}
        # `submitted_session_ids` stays: it tells `taken_back` that the change was sent, here or in an earlier list.
        going, over = ([{**c, **origin} for c in rows] for rows in (going, over))
        carried = {c['id']: c for c in [*going, *over]}
        listed = m.PublicationChangeList(id=command_id(db), department_id=actor.department_id, publication_id=publication.id,
                                         workspace_id=successor.id, changes=[carried[c['id']] for c in changes])
        db.add(listed)
        db.flush()
        states = {sh['id']: sh for sh in project_series_shifts(db, successor, workspace_shifts(db, successor.id))}
        # New records: a stored list that is changed in place looks unchanged and would not be written.
        carried.update({change['id']: {**change, 'after': [
            states[sh['id']] if latest[sh['id']] is sh else sh for sh in change['after']]} for change in going})
        listed.changes = [carried[c['id']] for c in changes]
        row.changes = [{**c, 'status': 'moved', 'moved_to_publication_id': publication.id} if c['id'] in carried else c
                       for c in row.changes]
        row.revision += 1
        history(db, actor, 'publication_change_lists', row, reason)
        for ident in candidates:
            set_aside(db, actor, db.get(m.Workspace, ident), reason)
        tell_authors(db, actor, publication, over, [c for c in going if c['id'] in sent], editors)
        planning.revalidate(db, successor)
    set_aside(db, actor, db.get(m.Workspace, row.workspace_id), reason)


def tell_authors(db, actor, publication, ended, resend, editors):
    """One notice for each author, and for who edited a change last: what ended, and what has to be sent again. It names
    duties, never people."""
    for author in sorted({c['actor_id'] for c in [*ended, *resend]} | set(editors.values())):
        duties = [{'type': sh['type_snapshot']['name'], 'start': sh['start'], 'end': sh['end'], 'message': c['ended']['message']}
                  for c in ended if author in {c['actor_id'], editors.get(c['id'])} for sh in c['before'][:1]]
        outbox(db, actor, f'changes-overtaken:{publication.id}:{author}', 'review', {
            'action': 'changes_overtaken', 'recipient_id': author, 'publication_id': publication.id, 'ended': duties,
            'send_again': sum(c['actor_id'] == author for c in resend)})
