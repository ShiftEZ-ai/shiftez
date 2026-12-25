"""A typed reason belongs to one person on one duty: a change to a published rota never hands it to somebody else."""
from datetime import timedelta

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import published_cover_alerts
from apps.api.snapshots import domain_snapshot
from packages.domain.generation import generate
from packages.domain.participation import replaced_participants
from packages.domain.time import aware
from packages.domain.validation import evaluate, finding_observations
from .governance_support import identity, transition
from .unit_seed import fast_publish, fast_shift, fast_workspace

FIRST = '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00'
SECOND = '2026-10-07T08:00:00+02:00', '2026-10-07T12:00:00+02:00'


@pytest.fixture(params=['sqlite', pytest.param('postgres', marks=pytest.mark.postgres)])
def rota(request):
    return request.getfixturevalue('h' if request.param == 'sqlite' else 'pg')


def leave(h, person_id, start=FIRST[0], end=FIRST[1]):
    h.command('coordinator', 'availability.record', {'person_id': person_id, 'start': start, 'end': end,
              'kind': 'actual_absence', 'private_reason': 'Synthetic leave'})


def manual_swaps(h):
    with transaction(h.app.state.engine, write=True) as db:
        department = db.get(m.Department, h.seed['department_id'])
        department.swap_auto_prepare = department.swap_auto_publish = False


def published(h, *, holder=1):
    """Person 0 holds the first duty, on leave and with a reason typed for that; `holder` has the next day's duty."""
    manual_swaps(h)
    typ = h.configure('assignment_types', {'name': 'Needs one person', 'starts_on': '2026-10-01',
        'definition': {'requirements': [{'minimum': 1}]}})['record']['id']
    leave(h, h.seed['people'][0])
    w = fast_shift(h, fast_workspace(h), *FIRST, typ=typ)['workspace']
    w = fast_shift(h, w, *SECOND, people=[h.seed['people'][holder]])['workspace']
    return issued(h, fast_publish(h, w)['publication_id'])


def issued(h, publication_id):
    shifts = h.get('coordinator', '/api/publications/' + publication_id)['snapshot']['shifts']
    return publication_id, *sorted(shifts, key=lambda row: aware(row['start']))


def change(h, publication_id, duty, kind, *, person=None, target=None, after=None):
    """One change to `duty`; `after` is the reply to the change before it."""
    payload = {'kind': kind, 'shift_id': duty['id'], 'reason': 'Arrange cover for a published duty'}
    if person is not None:
        payload['person_id'] = h.seed['people'][person]
    if kind != 'add':
        payload['assignment_id'] = duty['participants'][0]['id']
    if target is not None:
        payload['target_shift_id'] = target['id']
    if kind == 'swap':
        payload['target_assignment_id'] = target['participants'][0]['id']
    return h.command('coordinator', 'publication.change', payload, target=publication_id,
                     revision=after['workspace']['revision'] if after else None)


def place(h, draft, duty, person_id, reason):
    """One person on this duty of a draft, with a typed reason."""
    return h.command('coordinator', 'shift.update', {'workspace_id': draft['id'], 'shift_id': duty['id'],
        **{key: duty[key] for key in ('assignment_type_id', 'location_id', 'service_ids', 'start', 'end', 'attributes')},
        'participants': [{'person_id': person_id, 'start': duty['start'], 'end': duty['end']}],
        'override_reason': reason}, revision=draft['revision'])['workspace']


def undo(h, publication_id, reply, last):
    return h.command('coordinator', 'publication.change.undo', {'change_id': reply['change']['id'],
        'reason': 'Restore the published duty'}, target=publication_id, revision=last['workspace']['revision'])


def seats(h, duty_or_workspace):
    """What is stored about each person on each duty of that rota: the reason, its author and when it was given."""
    with transaction(h.app.state.engine) as db:
        shift = db.get(m.Shift, duty_or_workspace['id'])
        rows = db.execute(select(m.Shift, m.Assignment).join(m.Assignment, m.Assignment.shift_id == m.Shift.id).where(
            m.Shift.workspace_id == (shift.workspace_id if shift else duty_or_workspace['id'])))
        return {(aware(duty.start), seat.person_id): (seat.override_reason, seat.source, seat.source_actor_id, aware(seat.source_at))
                for duty, seat in rows}


def send(h, publication_id, reply, status=200):
    return h.command('coordinator', 'publication.changes.submit', {'reason': 'Send the change for review'},
                     target=publication_id, revision=reply['workspace']['revision'], status=status)


def errors(reply, person_id):
    assert reply['error']['code'] == 'VALIDATION_FAILED'
    return {f['code'] for f in reply['error']['details']['findings']
            if f['severity'] == 'error' and f.get('person_id') == person_id}


def test_replaced_participants_leave_the_reason_with_the_person_it_was_given_for():
    rows = [{'id': 'a', 'person_id': 'one', 'supervisor_person_id': None, 'override_reason': 'Given for one'},
            {'id': 'b', 'person_id': 'two', 'supervisor_person_id': 'one', 'override_reason': 'Given for two'}]
    before = [dict(row) for row in rows]
    new, stays = replaced_participants(rows, {'a': 'three'})
    assert (new['person_id'], new['override_reason']) == ('three', None)
    assert stays == {**rows[1], 'supervisor_person_id': 'three'}
    assert replaced_participants(rows, {'a': 'one'}) == rows == before


@pytest.mark.parametrize('kind', ['replace', 'add', 'swap', 'move'])
def test_whoever_comes_to_a_published_duty_starts_without_a_reason_and_undo_restores_it(rota, kind):
    h = rota
    publication_id, one, two = published(h)
    first, other, third = h.seed['people']
    before = seats(h, one)
    day, next_day = aware(FIRST[0]), aware(SECOND[0])
    held = before[day, first]
    assert held[0], 'the first person holds this duty with a reason'
    changed = change(h, publication_id, one, kind, person=2 if kind in {'replace', 'add'} else None,
                     target=two if kind in {'swap', 'move'} else None)
    now = seats(h, changed['workspace'])
    came = {'replace': [(day, third)], 'add': [(day, third)], 'move': [(next_day, first)],
            'swap': [(day, other), (next_day, first)]}[kind]
    assert {key: now[key][:3] for key in came} == dict.fromkeys(
        came, (None, 'swap' if kind == 'swap' else 'manual', h.seed['identities']['coordinator']))
    assert all(now[key][3] > held[3] for key in came), 'the placement is dated by this change'
    assert {key: seat for key, seat in now.items() if key not in came}.items() <= before.items(), 'who stays keeps their own'
    assert seats(h, undo(h, publication_id, changed, changed)['workspace']) == before


@pytest.mark.parametrize('kind', ['replace', 'add', 'swap'])
def test_leave_of_the_new_person_stops_the_change(rota, kind):
    h = rota
    publication_id, one, two = published(h)
    new = 1 if kind == 'swap' else 2
    changed = change(h, publication_id, one, kind, person=None if kind == 'swap' else new, target=two if kind == 'swap' else None)
    leave(h, h.seed['people'][new])
    assert 'UNAVAILABLE' in errors(send(h, publication_id, changed, status=422), h.seed['people'][new])


@pytest.mark.parametrize('path', ['replace', 'add', 'swap', 'staff exchange', 'staff give'])
def test_leave_of_the_new_person_after_publication(rota, path):
    h = rota
    publication_id, one, two = published(h)
    new = 2 if path in {'replace', 'add'} else 1
    first, person = h.seed['people'][0], h.seed['people'][new]
    if path.startswith('staff'):
        identity(h, 'staff_two', ['staff'], person)
        kind = path.split()[1]
        row = h.command('staff', 'swap.offer', {'publication_id': publication_id, 'kind': kind, 'recipient_person_id': person,
            'assignment_id': one['participants'][0]['id'], 'reason': 'Synthetic offer',
            'expires_at': (m.now() + timedelta(days=1)).isoformat()})['swap']
        row = (transition(h, row, 'accept', 'staff_two') if kind == 'give' else transition(h, row, 'counteroffer', 'staff_two',
               {'assignment_id': two['participants'][0]['id'], 'reason': 'I offer this duty'}))['swap']
        row = transition(h, row, 'confirm')['swap']
        candidate = h.lifecycle(transition(h, row, 'prepare', 'coordinator')['workspace'], 'submit')['workspace']
    else:
        candidate = send(h, publication_id, change(h, publication_id, one, path, person=None if path == 'swap' else new,
                                                   target=two if path == 'swap' else None))['workspace']
    candidate = h.lifecycle(candidate, 'approve', 'approver')['workspace']
    publication_id, duty, _ = issued(h, h.lifecycle(candidate, 'publish')['publication_id'])

    leave(h, person)
    with transaction(h.app.state.engine) as db:
        shift = db.get(m.Shift, duty['id'])
        workspace = db.get(m.Workspace, shift.workspace_id)
        live = finding_observations(evaluate(domain_snapshot(db, workspace, operational=True)))
        found = {'leave': {f['severity'] for f in live if f['code'] == 'UNAVAILABLE' and f['person_id'] == person},
                 'cover alert': published_cover_alerts.short_duties(db, workspace, [shift]) == {shift.id}}
    draft = h.workspace(base=publication_id)
    slot = next(row['id'] for row in h.detail(draft)['shifts'] if aware(row['start']) == aware(FIRST[0]))
    added = generate(h.snapshot(draft), time_budget_seconds=5)['additions']
    found |= {'auto-schedule fills the place': any(row['shift_id'] == slot for row in added),
              'with a reason': {p['person_id'] for p in duty['participants'] if p['override_reason']}}
    # Someone added beside the first person: that one still covers the duty, with their own reason.
    alone = path != 'add'
    assert found == {'leave': {'error'}, 'cover alert': alone, 'auto-schedule fills the place': alone,
                     'with a reason': set() if alone else {first}}


def test_a_limit_with_exceptions_is_not_excused_by_the_first_persons_reason(rota):
    h = rota
    new = h.seed['people'][2]
    h.policy({'kind': 'max_duties', 'maximum': 1, 'window': 'week'}, {'person_id': new}, exception=True)
    publication_id, one, _ = published(h, holder=2)  # the new person already has the one duty this week allows
    changed = change(h, publication_id, one, 'replace', person=2)
    assert {f['severity'] for f in changed['validation']['findings']
            if f['code'] == 'MAX_DUTIES' and f['person_id'] == new} == {'error'}
    assert 'MAX_DUTIES' in errors(send(h, publication_id, changed, status=422), new)


def test_a_person_taken_out_and_put_in_again_needs_a_new_reason_and_undo_returns_the_old_one(rota):
    h = rota
    first = h.seed['people'][0]
    h.policy({'kind': 'max_duties', 'maximum': 1, 'window': 'week'}, {'person_id': first}, exception=True)
    w = fast_shift(h, fast_workspace(h), *FIRST)['workspace']
    w = fast_shift(h, w, *SECOND, people=[])['workspace']
    empty = next(row for row in h.detail(w)['shifts'] if not row['participants'])
    w = place(h, w, empty, first, 'Agreed to a second duty this week')
    publication_id, _, duty = issued(h, fast_publish(h, w)['publication_id'])
    before, seat = seats(h, duty), (aware(SECOND[0]), first)
    assert before[seat][0]
    out = change(h, publication_id, duty, 'replace', person=2)
    back = change(h, publication_id, duty, 'add', person=0, after=out)
    assert seats(h, back['workspace'])[seat][0] is None
    assert 'MAX_DUTIES' in errors(send(h, publication_id, back, status=422), first)
    again = undo(h, publication_id, back, back)
    assert seats(h, undo(h, publication_id, out, again)['workspace']) == before


def carry(h, workspace, person_id, giver):
    """Store the change as it was stored before: the new person has the first person's reason, author and time."""
    with transaction(h.app.state.engine, write=True) as db:
        seat = db.scalar(select(m.Assignment).join(m.Shift, m.Shift.id == m.Assignment.shift_id).where(
            m.Shift.workspace_id == workspace['id'], m.Assignment.person_id == person_id))
        for key in ('override_reason', 'source', 'source_actor_id'):
            setattr(seat, key, giver[key])
        seat.source_at = aware(giver['source_at'])


@pytest.mark.parametrize('stage', ['unsent', 'sent', 'approved', 'reopened'])
def test_a_change_from_before_the_update_does_not_bring_a_carried_reason_through(rota, stage):
    h = rota
    publication_id, one, _ = published(h)
    new, giver = h.seed['people'][2], one['participants'][0]
    changed = change(h, publication_id, one, 'replace', person=2)
    if stage == 'unsent':
        carry(h, changed['workspace'], new, giver)
        leave(h, new)
        assert 'UNAVAILABLE' in errors(send(h, publication_id, changed, status=422), new)
        return
    candidate = send(h, publication_id, changed)['workspace']
    if stage == 'approved':
        candidate = h.lifecycle(candidate, 'approve', 'approver')['workspace']
    if stage == 'reopened':
        candidate = h.lifecycle(candidate, 'reopen')['workspace']
    carry(h, candidate, new, giver)
    leave(h, new)
    if stage != 'reopened':
        candidate = h.lifecycle(candidate, 'reopen')['workspace']
    candidate = h.lifecycle(candidate, 'validate')['workspace']  # a stored check must not stand in for the one at sending
    assert 'UNAVAILABLE' in errors(h.lifecycle(candidate, 'submit', status=422), new)


def test_a_reason_typed_in_a_reopened_change_stays(rota):
    h = rota
    publication_id, one, _ = published(h)
    other = h.seed['people'][1]
    candidate = send(h, publication_id, change(h, publication_id, one, 'replace', person=2))['workspace']
    candidate = h.lifecycle(candidate, 'reopen')['workspace']
    leave(h, other)
    duty = next(row for row in h.detail(candidate)['shifts'] if aware(row['start']) == aware(FIRST[0]))
    candidate = place(h, candidate, duty, other, 'Agreed with this person')
    sent = h.lifecycle(candidate, 'submit')['workspace']
    assert seats(h, sent)[aware(FIRST[0]), other][0] == 'Agreed with this person'


@pytest.mark.parametrize('listed', [False, True], ids=['no change list', 'beside a change list'])
def test_an_ordinary_draft_keeps_every_typed_reason(rota, listed):
    """A draft that starts from a published rota, its copy, Undo, Redo, a check, sending, reopening and sending again."""
    h = rota
    publication_id, one, two = published(h)
    first, holder, _ = h.seed['people']
    if listed:
        change(h, publication_id, two, 'replace', person=2)
    draft = h.workspace(base=publication_id)
    day = aware(FIRST[0])
    given = one['participants'][0]['override_reason']
    assert seats(h, draft)[day, first][0] == given
    leave(h, holder, *FIRST)
    duty = next(row for row in h.detail(draft)['shifts'] if aware(row['start']) == day)
    draft = place(h, draft, duty, holder, 'Agreed with this person')
    typed = seats(h, draft)
    assert typed[day, holder][0] == 'Agreed with this person' and (day, first) not in typed

    def step(kind):
        nonlocal draft
        draft = h.command('coordinator', kind, {'reason': 'Synthetic step'}, draft['id'], draft['revision'])['workspace']
        return seats(h, draft)

    assert step('workspace.undo')[day, first][0] == given
    assert step('workspace.redo') == typed
    copied = h.command('coordinator', 'workspace.create', {'name': 'Copy of the draft', 'starts_on': draft['starts_on'],
        'ends_on': draft['ends_on'], 'source_workspace_id': draft['id'], 'source_revision': draft['revision'],
        'copy_people': True, 'purpose': 'sandbox'})['workspace']
    assert seats(h, copied) == typed
    for kind in ('workspace.validate', 'workspace.submit', 'workspace.reopen', 'workspace.submit'):
        assert step(kind) == typed


@pytest.mark.parametrize('kind', ['give', 'exchange'])
def test_a_colleague_on_leave_is_not_eligible_for_a_duty_held_with_a_reason(rota, kind):
    h = rota
    publication_id, one, _ = published(h)
    colleague, assignment_id = h.seed['people'][1], one['participants'][0]['id']
    identity(h, 'staff_two', ['staff'], colleague)

    def eligible():
        options = h.get('staff', f'/api/swaps/options?assignment_id={assignment_id}&kind={kind}')
        return next(row['eligible'] for row in options['recipients'] if row['id'] == colleague)

    free = eligible()
    leave(h, colleague)
    assert (free, eligible()) == (True, False)
    refused = h.command('staff', 'swap.offer', {'publication_id': publication_id, 'assignment_id': assignment_id,
        'recipient_person_id': colleague, 'kind': kind, 'reason': 'Synthetic offer',
        'expires_at': (m.now() + timedelta(days=1)).isoformat()}, status=422)
    assert refused['error']['code'] == 'SWAP_INELIGIBLE'
