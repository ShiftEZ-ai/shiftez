"""A waiting change of a published rota when another change of that rota is published first: it goes on, on the session as it
is published now, or it ends with a reason and its author is told. A published swap is never taken back."""
import copy
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services.carried_changes import ENDINGS, carry, edited_since_sent
from apps.worker.main import deliver_notifications
from packages.contracts.schemas import PublicationChangeInput

from . import test_added_person_has_own_role as own_role
from .governance_support import identity
from .test_governed_leadership import activate, line, proposal
from .test_published_changes import configure_urgent
from .test_published_replace_hands_over import FIRST, colleague, duty_type, published, replace, roles
from .unit_seed import fast_publish, fast_shift, fast_workspace


# ---- What goes on and what ends, on plain sessions -------------------------------------------------------------------

def person(name, **values):
    return {'id': 'place-' + name, 'person_id': name, 'start': '2026-10-05T08:00:00+00:00', 'end': '2026-10-05T12:00:00+00:00',
            'participation': 'staff', 'overtime': False, 'team_lead': False, 'supervisor_person_id': None, 'segments': [],
            'override_reason': None, **values}


def session(ident, *people, **values):
    return {'id': ident, 'lineage_id': ident, 'assignment_type_id': 'type', 'type_revision': 1, 'type_snapshot': {'name': 'Clinic', 'definition': {}},
            'location_id': 'room', 'service_ids': ['clinic'], 'start': '2026-10-05T08:00:00+00:00',
            'end': '2026-10-05T12:00:00+00:00', 'cancelled': False, 'locked': False, 'attributes': {}, 'series_id': None,
            'participants': [p if isinstance(p, dict) else person(p) for p in people], **values}


def republished(row, prefix='new'):
    """The same session in the next publication: other ids, the same lineage."""
    row = copy.deepcopy(row)
    return {**row, 'id': f'{prefix}-{row["id"]}', 'participants': [
        {**p, 'id': f'{prefix}-{row["id"]}-{p["person_id"]}'} for p in row['participants']]}


def waiting(kind, before, after, **values):
    return {'id': values.pop('ident', 'c1'), 'kind': kind, 'status': 'draft', 'actor_id': 'author', 'shift_id': before[0]['id'],
            'assignment_id': None, 'target_shift_id': None, 'target_assignment_id': None, 'person_id': None,
            'workspace_id': 'list', 'before': [republished(r, 'old') for r in before],
            'after': [republished(r, 'old') for r in after], **values}


SUPERVISED = {'name': 'Clinic', 'definition': {'supervision': {'trainee_category_ids': ['junior'], 'capability_id': 'lead'}}}


def facts(*trainees):
    """The checked inputs that say who is a trainee on a supervised duty."""
    always = {'starts_on': '2020-01-01', 'ends_on': None}
    return {'organisation': {'timezone': 'UTC'}, 'categories': {'junior': always},
            'memberships': [{'person_id': name, 'category_id': 'junior', **always} for name in trainees]}


def carried(changes, issued, now, trainees=()):
    now = [republished(row) for row in now]
    going, ended = carry(None, changes, issued, now, [republished(row, 'copy') for row in now], lambda: facts(*trainees))
    # The ids are the ones of the new publication and of its copy.
    for change in going:
        assert change['shift_id'].startswith('new-') and all(row['id'].startswith('copy-new-') for row in change['after'])
        assert not change.get('assignment_id') or change['assignment_id'].startswith('new-')
        assert not change.get('target_assignment_id') or change['target_assignment_id'].startswith('new-')
    return going, ended


def people(row):
    return sorted(p['person_id'] for p in row['participants'])


A, B = session('s', 'ann'), session('t', 'bob', start='2026-10-06T08:00:00+00:00', end='2026-10-06T12:00:00+00:00')
ADD = waiting('add', [A], [session('s', 'ann', 'cy')], person_id='cy')
REPLACE = waiting('replace', [A], [session('s', 'cy')], assignment_id='place-ann', person_id='cy')
ABSENCE = waiting('absence', [A], [session('s')], assignment_id='place-ann')
CANCEL = waiting('cancel', [A], [session('s', 'ann', cancelled=True, cancellation_reason='Room closed')])
MOVE = waiting('move', [A, B], [session('s'), {**B, 'participants': [person('bob'), person('ann')]}],
               assignment_id='place-ann', target_shift_id='t')
SWAP = waiting('swap', [A, B], [session('s', 'bob'), {**B, 'participants': [person('ann')]}],
               assignment_id='place-ann', target_shift_id='t', target_assignment_id='place-bob')


@pytest.mark.parametrize('change, now, expected', [
    (ADD, [session('s', 'bob')], [['bob', 'cy']]),            # Ann was swapped for Bob: Cy joins Bob, Ann stays off
    (ADD, [session('s')], [['cy']]),
    (REPLACE, [session('s', 'ann', 'dee')], [['cy', 'dee']]),  # Dee joined meanwhile and stays
    (ABSENCE, [session('s', 'ann', 'dee')], [['dee']]),
    (MOVE, [session('s', 'ann', 'dee'), B], [['dee'], ['ann', 'bob']]),
    (SWAP, [A, {**B, 'participants': [person('bob'), person('dee')]}], [['bob'], ['ann', 'dee']]),
    (CANCEL, [A], [['ann']]),
], ids=['add-after-swap', 'add-after-absence', 'replace', 'absence', 'move', 'swap', 'cancel'])
def test_a_change_goes_on_with_the_people_of_today(change, now, expected):
    issued = [A, B]
    now = now if len(now) == 2 else [*now, B]
    going, ended = carried([change], issued, now)
    assert not ended and [people(row) for row in going[0]['after']] == expected
    assert [people(row) for row in going[0]['before']] == [people(row) for row in now[:len(expected)]]
    assert going[0]['session_changed'] == (change is not CANCEL)
    assert going[0]['after'][0]['cancelled'] == (change is CANCEL)


@pytest.mark.parametrize('change, now, code', [
    (REPLACE, [session('s', 'bob')], 'person_left'),
    (ABSENCE, [session('s', 'bob')], 'person_left'),
    (MOVE, [session('s', 'dee')], 'person_left'),
    (SWAP, [A, {**B, 'participants': [person('dee')]}], 'person_left'),
    (REPLACE, [session('s', person('ann', end='2026-10-05T10:00:00+00:00'))], 'person_changed'),
    (REPLACE, [session('s', person('ann', team_lead=True))], 'person_changed'),
    (ADD, [session('s', 'ann', 'cy')], 'person_joined'),
    (REPLACE, [session('s', 'ann', 'cy')], 'person_joined'),
    (ADD, [session('s', 'ann', start='2026-10-05T09:00:00+00:00')], 'moved'),
    (ADD, [session('s', 'ann', location_id='other')], 'moved'),
    (ADD, [session('s', 'ann', cancelled=True)], 'closed'),
    (ADD, [session('s', 'ann', locked=True)], 'locked'),
    (CANCEL, [session('s', 'bob')], 'session_changed'),
    (ADD, [B], 'removed'),
    (MOVE, [A], 'removed'),
])
def test_a_change_ends_when_what_it_changes_is_gone_or_different(change, now, code):
    now = now if len(now) == 2 or change in (ADD, MOVE) and code == 'removed' else [*now, B]
    going, ended = carried([change], [A, B], now)
    assert not going and (ended[0]['status'], ended[0]['ended']['code']) == ('withdrawn', code)
    assert ended[0]['ended']['message'] == ENDINGS[code]


def test_whoever_comes_has_nothing_of_who_leaves():
    """Their role is their own on that duty, by the rule for a new change; the hours are those of the place."""
    trainee = person('ann', participation='trainee', overtime=True, supervisor_person_id='sue', override_reason='Given for Ann')
    issued = session('s', trainee, 'sue', type_snapshot=SUPERVISED)
    now = session('s', trainee, 'sue', 'dee', type_snapshot=SUPERVISED)
    going, ended = carried([waiting('replace', [issued], [session('s', 'cy', 'sue')], assignment_id='place-ann', person_id='cy')],
                           [issued], [now])
    assert not ended
    new = next(p for p in going[0]['after'][0]['participants'] if p['person_id'] == 'cy')
    assert (new['participation'], new['overtime'], new['supervisor_person_id'], new['override_reason']) == ('staff', False, None, None)
    assert people(going[0]['after'][0]) == ['cy', 'dee', 'sue']


@pytest.mark.parametrize('kind', ['replace', 'add'])
@pytest.mark.parametrize('on_duty, trainees, code', [
    (['sue', 'bea'], ['cy'], None), (['sue'], ['cy'], 'supervisor_left'), (['bea'], ['cy'], None),
    (['sue', 'bea'], [], 'role_changed')], ids=['both-there', 'chosen-one-gone', 'other-one-gone', 'no-trainee-any-more'])
def test_the_supervisor_the_planner_chose_counts_and_has_to_be_there(kind, on_duty, trainees, code):
    """Sue supervised Ann on the published duty. For Cy the planner chose Bea."""
    ann = person('ann', participation='trainee', supervisor_person_id='sue')
    issued = session('s', ann, 'sue', 'bea', type_snapshot=SUPERVISED)
    now = session('s', {**ann, 'supervisor_person_id': on_duty[0]}, *on_duty, type_snapshot=SUPERVISED)
    change = waiting(kind, [issued], [session('s', person('cy', participation='trainee', supervisor_person_id='bea'), 'sue', 'bea')],
                     person_id='cy', supervisor_person_id='bea', **({'assignment_id': 'place-ann'} if kind == 'replace' else {}))
    going, ended = carried([change], [issued], [now], trainees)
    assert [c['ended']['code'] for c in ended] == ([code] if code else [])
    if not code:
        new = next(p for p in going[0]['after'][0]['participants'] if p['person_id'] == 'cy')
        # Nobody chose the role, so none is saved as chosen; the change names it by rank.
        assert (new['participation'], new['role_on_duty'], new['supervisor_person_id']) == ('staff', 'trainee', 'bea')


@pytest.mark.parametrize('there, codes', [(['sue'], ['supervisor_left']), (['sue', 'bea'], [])], ids=['not-there', 'there'])
def test_a_chosen_supervisor_counts_also_when_the_published_duty_never_had_them(there, codes):
    ann = person('ann', participation='trainee', supervisor_person_id='sue')
    issued = session('s', ann, 'sue', type_snapshot=SUPERVISED)
    change = waiting('replace', [issued], [session('s', person('cy', participation='trainee', supervisor_person_id='bea'), 'sue')],
                     assignment_id='place-ann', person_id='cy')
    going, ended = carried([change], [issued], [session('s', ann, *there, type_snapshot=SUPERVISED)], ['cy'])
    assert [c['ended']['code'] for c in ended] == codes
    assert [p['supervisor_person_id'] for c in going for p in c['after'][0]['participants'] if p['person_id'] == 'cy'] == ([] if codes else ['bea'])


@pytest.mark.parametrize('held, named, now', [('sue', None, None), ('sue', 'sue', 'sue'), ('bea', None, 'bea')],
                         ids=['taken-along', 'same-one-chosen', 'other-one-chosen'])
def test_a_change_tells_by_its_own_before_and_after_what_was_chosen(held, named, now):
    """Equal to what the place had: taken along with it (as changes were stored before a supervisor could be named), and a new
    change names nobody then. Different, or named in the change: chosen."""
    ann = person('ann', participation='trainee', supervisor_person_id='sue')
    issued = session('s', ann, 'sue', 'bea', type_snapshot=SUPERVISED)
    change = waiting('replace', [issued], [session('s', person('cy', participation='trainee', supervisor_person_id=held), 'sue', 'bea')],
                     assignment_id='place-ann', person_id='cy', supervisor_person_id=named)
    going, ended = carried([change], [issued], [issued], ['cy'])
    assert not ended
    assert next(p for p in going[0]['after'][0]['participants'] if p['person_id'] == 'cy')['supervisor_person_id'] == now


@pytest.mark.parametrize('kind', ['move', 'swap'])
def test_no_supervisor_comes_along_with_a_place(kind):
    """Sue supervised Ann when the change was made, and Tom does now: neither is taken along to another duty or to another person."""
    ann = person('ann', participation='trainee', supervisor_person_id='sue')
    issued, now = session('s', ann, 'sue'), session('s', {**ann, 'supervisor_person_id': 'tom'}, 'tom')
    to = {**B, 'participants': [person('bob')]}
    after = [session('s', *(['bob'] if kind == 'swap' else []), 'sue'), {**B, 'participants': [ann, *([] if kind == 'swap' else [person('bob')])]}]
    change = waiting(kind, [issued, to], after, assignment_id='place-ann', target_shift_id='t',
                     **({'target_assignment_id': 'place-bob'} if kind == 'swap' else {}))
    going, ended = carried([change], [issued, to], [now, to])
    assert not ended
    came = next(p for p in going[0]['after'][1 if kind == 'move' else 0]['participants'] if p['person_id'] == ('ann' if kind == 'move' else 'bob'))
    assert (came['participation'], came['supervisor_person_id']) == ('staff', None)


UNDER = [person('ann', participation='trainee', supervisor_person_id='sue'), 'sue', 'bea']
OPEN = [person('ann', participation='trainee'), 'bea']
OVER = waiting('supervise', [session('s', *UNDER)], [session('s', person('ann', participation='trainee', supervisor_person_id='bea'), 'sue', 'bea')],
               person_id='ann', supervisor_person_id='bea')
GONE = waiting('absence', [session('s', *UNDER)], [session('s', *OPEN)], assignment_id='place-sue', ident='c0')


@pytest.mark.parametrize('changes, now, ends', [
    ([OVER], [*UNDER, 'dee'], None),
    ([GONE, OVER], [*UNDER, 'dee'], None),
    ([GONE], [*UNDER, 'dee'], None),
    ([OVER], UNDER[:2], 'supervisor_left'),
    ([OVER], UNDER[1:], 'person_left'),
    ([OVER], [person('ann', supervisor_person_id='sue'), 'sue', 'bea'], 'person_changed'),
    ([OVER], [person('ann', participation='trainee', supervisor_person_id='dee'), 'sue', 'bea', 'dee'], 'handover_changed'),
], ids=['another-supervisor', 'absent-then-named', 'absent-nobody-named', 'the-one-named-left', 'the-trainee-left',
        'no-trainee-now', 'has-another-already'])
def test_who_supervises_a_trainee_who_stays_goes_on_or_ends(changes, now, ends):
    going, ended = carried(changes, [session('s', *UNDER)], [session('s', *now)])
    if ends:
        assert not going and [c['ended']['code'] for c in ended] == [ends]
        return
    assert not ended and len(going) == len(changes)
    [row] = going[-1]['after']
    assert people(row) == sorted(['ann', 'bea', 'dee'] + (['sue'] if changes == [OVER] else []))
    assert {p['person_id']: p['supervisor_person_id'] for p in row['participants']}['ann'] == (None if changes == [GONE] else 'bea')


def test_a_supervisor_named_for_somebody_who_only_just_comes_ends_or_goes_on_with_them():
    first = session('s', 'bea')
    comes = waiting('add', [first], [session('s', 'bea', person('ann', participation='trainee'))], person_id='ann', ident='c0')
    named = waiting('supervise', comes['after'], comes['after'], person_id='ann', supervisor_person_id='bea')
    named['shift_id'] = comes['shift_id']
    issued = [{**first, 'type_snapshot': SUPERVISED}]
    going, ended = carried([comes, named], issued, issued, ['ann'])
    assert not ended and next(p for p in going[-1]['after'][0]['participants'] if p['person_id'] == 'ann')['supervisor_person_id'] == 'bea'
    going, ended = carried([named], issued, issued, ['ann'])
    assert not going and ended[0]['ended']['code'] == 'person_left'


def test_when_one_change_cannot_be_made_the_others_on_that_session_end_with_it():
    """The first adds Cy, the second somebody whose supervisor left: neither goes on, and the session is as it is published."""
    issued = session('s', 'ann', 'bea', type_snapshot=SUPERVISED)
    other = waiting('add', [B], [{**B, 'participants': [person('bob'), person('eve')]}], person_id='eve', ident='c3')
    first = waiting('add', [issued], [session('s', 'ann', 'bea', 'dee')], person_id='dee', ident='c1')
    second = waiting('add', [issued], [session('s', 'ann', 'bea', 'dee', 'cy')], person_id='cy', supervisor_person_id='bea', ident='c2')
    going, ended = carried([first, second, other], [issued, B], [session('s', 'ann', type_snapshot=SUPERVISED), B], ['cy'])
    assert [(c['id'], c['ended']['code']) for c in ended] == [('c1', 'together'), ('c2', 'supervisor_left')]
    assert [(c['id'], people(c['after'][0])) for c in going] == [('c3', ['bob', 'eve'])]


def test_a_replacement_keeps_its_own_origin_and_never_todays_reason():
    now = session('s', person('ann', override_reason='Agreed for Ann'))
    going, _ = carried([REPLACE], [A], [now])
    assert going[0]['after'][0]['participants'][0]['override_reason'] is None


def test_changes_to_one_session_end_together_and_others_go_on():
    """The cover for an absence never stays as a second person beside the one who took the duty."""
    cover = waiting('add', [session('s')], [session('s', 'cy')], person_id='cy', ident='c2')
    other = waiting('add', [B], [{**B, 'participants': [person('bob'), person('dee')]}], person_id='dee', ident='c3')
    going, ended = carried([ABSENCE, cover, other], [A, B], [session('s', 'eve'), B])
    assert [c['id'] for c in going] == ['c3']
    assert [(c['id'], c['ended']['code']) for c in ended] == [('c1', 'person_left'), ('c2', 'together')]


def test_an_absence_and_its_cover_go_on_together():
    cover = waiting('add', [session('s')], [session('s', 'cy')], person_id='cy', ident='c2')
    going, ended = carried([ABSENCE, cover], [A], [session('s', 'ann', 'dee')])
    assert not ended and [people(c['after'][0]) for c in going] == [['dee'], ['cy', 'dee']]
    assert people(going[1]['before'][0]) == ['dee']


@pytest.mark.parametrize('before', [True, False], ids=['a-twin', 'a-new-session-in-its-place'])
def test_a_removed_session_never_passes_its_change_to_another_at_the_same_time_and_place(before):
    twin = session('twin', 'ann')
    going, ended = carried([REPLACE], [A, twin] if before else [A], [twin])
    assert not going and ended[0]['ended']['code'] == 'removed' and ended[0]['ended']['sessions'] == []


def in_draft(row, *people, **values):
    """The session in the copy of the rota that was sent: another id, the same lineage."""
    return {**copy.deepcopy(row), 'id': 'sent-' + row['id'], 'participants': [
        p if isinstance(p, dict) else person(p) for p in people] or copy.deepcopy(row['participants']), **values}


@pytest.mark.parametrize('draft, edited', [
    ([in_draft(A, 'cy'), in_draft(B)], set()),
    ([in_draft(A, 'dee'), in_draft(B)], {'c1'}),
    ([in_draft(A, person('cy', override_reason='Agreed with Cy')), in_draft(B)], {'c1'}),
    ([in_draft(A, person('cy', end='2026-10-05T10:00:00+00:00')), in_draft(B)], {'c1'}),
    ([in_draft(A, 'cy', locked=True), in_draft(B)], {'c1'}),
    ([in_draft(A, 'cy'), in_draft(B, 'bob', 'eve')], {'c2'}),
    ([in_draft(A, 'cy'), in_draft(B), session('added', 'eve')], {'c1', 'c2'}),
    ([in_draft(A, 'cy')], {'c2'}),
], ids=['as-sent', 'person', 'reason', 'hours', 'locked', 'other-change', 'added-session', 'removed-session'])
def test_every_edit_in_a_reopened_draft_is_seen(draft, edited):
    other = waiting('add', [B], [{**B, 'participants': [person('bob')]}], person_id='bob', ident='c2')
    assert edited_since_sent([REPLACE, other], [A, B], draft).keys() == edited


@pytest.mark.parametrize('draft, before, after', [
    ([in_draft(A, 'cy'), in_draft(B, 'eve')], [['ann'], ['bob']], [['cy'], ['eve']]),
    ([in_draft(A, 'cy')], [['ann'], ['bob']], [['cy'], []]),
    ([in_draft(A, 'cy'), in_draft(B), session('added', 'eve')], [['ann']], [['cy'], ['eve']]),
], ids=['edited', 'removed', 'added'])
def test_an_edit_to_a_session_nobody_changed_ends_the_change_and_is_shown_with_it(draft, before, after):
    was, left = edited_since_sent([REPLACE], [A, B], draft)['c1']
    assert ([people(row) for row in was], [people(row) for row in left]) == (before, after)
    # The list pairs them by id.
    assert {row['id'] for row in was} <= {row['id'] for row in left}


@pytest.mark.parametrize('on_same_session', [False, True])
def test_a_change_that_was_undone_still_stands_in_the_draft_and_is_no_edit(on_same_session):
    """Undo takes a change out of the list, not out of the reopened draft: the kept change goes on."""
    base, start = (A, 'cy') if on_same_session else (B, 'bob')
    undone = {**waiting('add', [base], [{**base, 'participants': [person(start), person('dee')]}], person_id='dee', ident='c2'),
              'status': 'withdrawn'}
    draft = [in_draft(A, 'cy', 'dee'), in_draft(B)] if on_same_session else [in_draft(A, 'cy'), in_draft(B, 'bob', 'dee')]
    assert not edited_since_sent([REPLACE, undone], [A, B], draft)
    # An edit by hand is still seen, and only the kept change ends.
    draft[0] = in_draft(A, 'eve')
    assert edited_since_sent([REPLACE, undone], [A, B], draft).keys() == {'c1'}


def test_a_reason_that_the_reopening_cleared_is_no_edit():
    sent = {**REPLACE, 'after': [session('s', person('cy', override_reason='Given for Ann'))]}
    assert not edited_since_sent([sent], [A, B], [in_draft(A, 'cy'), in_draft(B)])


# ---- Through the commands a coordinator, an approver and the staff use -----------------------------------------------

both_databases = pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)

def issued(h):
    with transaction(h.app.state.engine, write=True) as db:
        department = db.get(m.Department, h.seed['department_id'])
        department.swap_auto_prepare = department.swap_auto_publish = False
    identity(h, 'staff_two', ['staff'], h.seed['people'][1])
    w = fast_shift(h, fast_workspace(h))['workspace']
    w = fast_shift(h, w, '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00', people=[h.seed['people'][1]])['workspace']
    pub = fast_publish(h, w)['publication_id']
    return pub, sessions(h, pub)


def sessions(h, pub):
    return h.get('coordinator', '/api/publications/' + pub)['snapshot']['shifts']


def on(h, pub):
    return [{p['person_id'] for p in row['participants']} for row in sessions(h, pub)]


def only(rows):
    assert len(rows) == 1, rows
    return rows[0]


def pending(h, pub):
    """The list as its page reads it: the marks of an overtaken change are there only where they apply."""
    listed = h.get('coordinator', f'/api/publications/{pub}/pending-changes')
    return {**listed, 'changes': [{'session_changed': False, 'send_again': False, 'ended': {'code': None}, **c} for c in listed['changes']]}


def prepare(h, pub, shift, kind='add', **values):
    listed = pending(h, pub)['workspace']
    values = {'person_id': h.seed['people'][2], **({'assignment_id': shift['participants'][0]['id']} if kind == 'replace' else {}), **values}
    return h.command('coordinator', 'publication.change', {'kind': kind, 'shift_id': shift['id'], 'reason': 'Arrange cover', **values},
                     target=pub, revision=listed['revision'] if listed else None)


def send(h, pub):
    return h.command('coordinator', 'publication.changes.submit', {'reason': 'Review the change'}, target=pub,
                     revision=pending(h, pub)['workspace']['revision'])['workspace']


def approved(h, workspace):
    return h.lifecycle(workspace, 'approve', 'approver')['workspace']


def prepared_swap(h, pub, shift):
    """Staff One gives the duty to Staff Two; approved, not published yet."""
    def step(row, action, who='staff'):
        return h.command(who, 'swap.' + action, {'reason': 'Agreed'}, row['id'], row['revision'])
    row = h.command('staff', 'swap.offer', {'kind': 'give', 'publication_id': pub, 'assignment_id': shift['participants'][0]['id'],
        'recipient_person_id': h.seed['people'][1], 'expires_at': (m.now() + timedelta(hours=12)).isoformat(), 'reason': 'Please'})['swap']
    row = step(row, 'accept', 'staff_two')['swap']
    row = step(row, 'confirm')['swap']
    return approved(h, h.lifecycle(step(row, 'prepare', 'coordinator')['workspace'], 'submit')['workspace'])


def swapped(h, pub, shift):
    return h.lifecycle(prepared_swap(h, pub, shift), 'publish')['publication_id']


def overtaken_notice(h, pub):
    """The notices of this publication's overtaken changes, delivered as the worker does."""
    with transaction(h.app.state.engine, write=True) as db:
        events = [e for e in db.scalars(select(m.Outbox).where(m.Outbox.kind == 'review'))
                  if e.payload.get('action') == 'changes_overtaken' and e.payload['publication_id'] == pub]
        for event in events:
            deliver_notifications(db, event)
        return [(note.identity_id, note.title, note.message) for event in events
                for note in db.scalars(select(m.Notification).where(m.Notification.outbox_id == event.id))]


@both_databases
def test_the_stored_change_names_the_sessions_of_the_new_list(h):
    pub, shifts = issued(h)
    prepare(h, pub, shifts[0])
    new = swapped(h, pub, shifts[0])
    with transaction(h.app.state.engine) as db:
        row = db.scalar(select(m.PublicationChangeList).where(m.PublicationChangeList.publication_id == new))
        change = only(row.changes)
        assert change['workspace_id'] == row.workspace_id
        # As the rota's own reading projects them, which the copy made while publishing does not have yet.
        from apps.api.snapshots import project_series_shifts, workspace_shifts
        workspace = db.get(m.Workspace, row.workspace_id)
        stored = {sh['id']: sh for sh in project_series_shifts(db, workspace, workspace_shifts(db, workspace.id))}
        assert change['after'] == [stored[sh['id']] for sh in change['after']]


@both_databases
def test_a_prepared_addition_never_takes_back_a_published_swap(h):
    one, two, three = h.seed['people'][:3]
    pub, shifts = issued(h)
    prepare(h, pub, shifts[0])
    new = swapped(h, pub, shifts[0])
    change = only(pending(h, new)['changes'])
    assert change['status'] == 'draft' and change['session_changed'] and not change['send_again']
    assert change['sessions'][0]['before_person_ids'] == [two] and set(change['sessions'][0]['after_person_ids']) == {two, three}
    assert overtaken_notice(h, new) == []
    workspace = send(h, new)
    seen = only(h.get('approver', '/api/workspaces/' + workspace['id'])['change_diff']['sessions'])
    assert [p['person_id'] for p in seen['before']['participants']] == [two] and seen['changes'][0].get('session_changed')
    assert {p['person_id'] for p in seen['after']['participants']} == {two, three}
    final = h.lifecycle(approved(h, workspace), 'publish')['publication_id']
    assert on(h, final) == [{two, three}, {two}] and one not in on(h, final)[0]


@both_databases
def test_a_waiting_change_goes_on_when_its_archived_rota_is_changed_and_comes_back(h):
    """The rota that takes an archived one's place is made from it, so its waiting changes are not left behind (issue 4840)."""
    one, two, three = h.seed['people'][:3]
    pub, shifts = issued(h)
    prepare(h, pub, shifts[0])
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Publication, pub)
        old, days = row.workspace_id, {'starts_on': row.starts_on.isoformat(), 'ends_on': row.ends_on.isoformat()}
    h.lifecycle(h.detail({'id': old})['workspace'], 'archive')
    again = h.command('coordinator', 'workspace.create', {'name': 'As worked', 'replaces_publication_id': pub, **days})['workspace']
    new = h.publish(h.detail(again)['workspace'])['publication_id']
    change = only(pending(h, new)['changes'])
    assert change['status'] == 'draft' and not change['session_changed']
    final = h.lifecycle(approved(h, send(h, new)), 'publish')['publication_id']
    assert on(h, final) == [{one, three}, {two}]


@both_databases
def test_a_prepared_replacement_of_somebody_who_left_ends_and_tells_its_author(h):
    two, three = h.seed['people'][1:3]
    pub, shifts = issued(h)
    prepare(h, pub, shifts[0], 'replace')
    prepare(h, pub, shifts[1])
    new = swapped(h, pub, shifts[0])
    ended, going = pending(h, new)['changes']
    assert (ended['status'], ended['ended']['code'], going['status'], going['session_changed']) == ('withdrawn', 'person_left', 'draft', False)
    assert ended['ended']['sessions'][0]['person_ids'] == [two] and ended['sessions'][0]['after_person_ids'] == [three]
    # The same coordinator published the swap: they are told all the same, once, without anybody's name.
    (reader, title, message) = only(overtaken_notice(h, new))
    assert reader == h.seed['identities']['coordinator'] and title == 'A change you prepared ended'
    assert 'Sun 04 Oct 2026 08:00' in message and ENDINGS['person_left'] in message
    # The line goes away on request; the other change is sent alone.
    seen = h.command('coordinator', 'publication.change.undo', {'change_id': ended['id'], 'reason': 'Seen'}, target=new,
                     revision=pending(h, new)['workspace']['revision'])
    assert seen['changes'][0]['ended']['dismissed'] and seen['changes'][1]['status'] == 'draft'
    final = h.lifecycle(approved(h, send(h, new)), 'publish')['publication_id']
    assert on(h, final) == [{two}, {two, three}]


@both_databases
@pytest.mark.parametrize('state', ['submitted', 'approved'])
def test_a_sent_change_goes_back_to_the_list_when_the_rota_changes_first(h, state):
    two, three = h.seed['people'][1:3]
    pub, shifts = issued(h)
    swap = prepared_swap(h, pub, shifts[0])
    prepare(h, pub, shifts[0])
    sent = send(h, pub)
    sent = approved(h, sent) if state == 'approved' else sent
    new = h.lifecycle(swap, 'publish')['publication_id']
    change = only(pending(h, new)['changes'])
    assert change['status'] == 'draft' and change['send_again'] and not change['submitted_at']
    (_, title, message) = only(overtaken_notice(h, new))
    assert title == 'Send your changes again' and '1 of your changes' in message
    # What was approved was a change of the earlier rota: neither step goes on with it.
    current = h.detail(sent)['workspace']
    assert current['archived_at']
    step, role = ('publish', 'coordinator') if state == 'approved' else ('approve', 'approver')
    assert h.lifecycle(current, step, role, status=409)['error']['code'] == 'WORKFLOW_STATE'
    again = send(h, new)
    assert not pending(h, new)['changes'][0]['send_again']
    final = h.lifecycle(approved(h, again), 'publish')['publication_id']
    assert on(h, final) == [{two, three}, {two}]


@both_databases
def test_a_sent_change_that_ends_is_taken_off_the_list_and_its_page_never_shows_the_sent_sessions(h):
    """That a change was sent before is kept for the server's own checks (`taken_back`)."""
    two, three = h.seed['people'][1:3]
    pub, shifts = issued(h)
    swap = prepared_swap(h, pub, shifts[0])
    prepare(h, pub, shifts[0], 'replace')
    prepare(h, pub, shifts[1])
    send(h, pub)
    new = h.lifecycle(swap, 'publish')['publication_id']
    with transaction(h.app.state.engine) as db:
        stored = db.scalar(select(m.PublicationChangeList).where(m.PublicationChangeList.publication_id == new)).changes
        assert all(c['submitted_session_ids'] for c in stored)
    listed = pending(h, new)
    ended, going = listed['changes']
    assert (ended['ended']['code'], going['status'], going['send_again']) == ('person_left', 'draft', True)
    assert 'submitted_session_ids' not in str(listed)
    seen = h.command('coordinator', 'publication.change.undo', {'change_id': ended['id'], 'reason': 'Seen'}, target=new,
                     revision=listed['workspace']['revision'])
    assert seen['changes'][0]['ended']['dismissed'] and seen['changes'][1]['status'] == 'draft'
    assert 'submitted_session_ids' not in str(seen) and on(h, new) == [{two}, {two}]
    final = h.lifecycle(approved(h, send(h, new)), 'publish')['publication_id']
    assert on(h, final) == [{two}, {two, three}]


def place(h, draft, shift, person_id, reason):
    """One person on this session of a reopened draft, as its editor saves it."""
    duty = next(row for row in h.detail(draft)['shifts'] if row['start'] == shift['start'])
    return h.command('coordinator', 'shift.update', {'workspace_id': draft['id'], 'shift_id': duty['id'],
        **{key: duty[key] for key in ('assignment_type_id', 'location_id', 'service_ids', 'start', 'end', 'attributes')},
        'participants': [{'person_id': person_id, 'start': duty['start'], 'end': duty['end']}], 'override_reason': reason},
        revision=draft['revision'])['workspace']


@both_databases
@pytest.mark.parametrize('edit', [None, 'person', 'person-on-leave', 'other-session', 'sent-again'])
def test_an_edit_in_a_reopened_change_is_never_lost_without_a_word(h, edit):
    """The list keeps the change as it was first sent; what was typed in its reopened draft must not vanish behind it."""
    one, two, three = h.seed['people'][:3]
    pub, shifts = issued(h)
    prepare(h, pub, shifts[0], 'replace')
    draft = h.lifecycle(send(h, pub), 'reopen')['workspace']
    if edit == 'person-on-leave':
        h.command('coordinator', 'availability.record', {'person_id': two, 'start': shifts[0]['start'], 'end': shifts[0]['end'],
                  'kind': 'actual_absence', 'private_reason': 'Synthetic leave'})
        draft = h.detail(draft)['workspace']
    if edit:
        shift, person_id = (shifts[1], three) if edit == 'other-session' else (shifts[0], two)
        draft = place(h, draft, shift, person_id, 'Agreed with this person')
    if edit == 'sent-again':
        h.lifecycle(draft, 'submit')
    new = h.publish(h.workspace('Another change', base=pub))['publication_id']
    assert on(h, new) == [{one}, {two}]
    change = only(pending(h, new)['changes'])
    (reader, title, message) = only(overtaken_notice(h, new))
    assert reader == h.seed['identities']['coordinator']
    # The draft stays as its planner left it, with what was typed, and nobody can delete it from the archive.
    kept = h.detail(draft)
    assert kept['workspace']['archived_at'] and 'workspace.delete_draft' not in kept['workspace']['allowed_actions']
    assert [{p['person_id'] for p in row['participants']} for row in kept['shifts']] == [
        {three if edit in (None, 'other-session') else two}, {three if edit == 'other-session' else two}]
    if edit == 'person-on-leave':
        assert kept['shifts'][0]['participants'][0]['override_reason'] == 'Agreed with this person'
    if edit is None:
        assert change['status'] == 'draft' and change['send_again'] and title == 'Send your changes again'
        assert change['sessions'][0]['after_person_ids'] == [three]
        return
    assert (change['status'], change['ended']['code']) == ('withdrawn', 'edited')
    assert title == 'A change you prepared ended' and ENDINGS['edited'] in message and 'Agreed' not in message
    # Yours is what the planner last put there, beside who is on the session now.
    yours = [(row['before_person_ids'], row['after_person_ids']) for row in change['sessions']]
    now = [row['person_ids'] for row in change['ended']['sessions']]
    assert (yours, now) == (([([one], [three]), ([two], [three])], [[one], [two]]) if edit == 'other-session'
                            else ([([one], [two])], [[one]]))


@both_databases
@pytest.mark.parametrize('back, edit', [
    ([('reopen', 'coordinator')], None),
    ([('reopen', 'approver')], None),
    ([('archive', 'coordinator')], None),
    ([('reopen', 'coordinator'), ('archive', 'coordinator'), ('restore', 'coordinator')], None),
    ([('reopen', 'coordinator')], 'sent-alone-twice'),
    ([('reopen', 'coordinator')], 'prepared-again'),
    ([('reopen', 'coordinator')], 'person'),
    ([('reopen', 'coordinator')], 'other-session'),
], ids=['reopened', 'returned', 'archived', 'restored', 'sent-alone-twice', 'prepared-again', 'edited', 'other-session-edited'])
def test_a_change_goes_on_after_the_other_one_of_its_draft_was_sent_alone(h, back, edit):
    """Two changes were sent together. The draft that came back still holds both, and that is no edit to the one that waits.
    So it is when the other one was taken back and prepared anew for somebody else. An edit by hand in that draft is still seen."""
    one, two, three = h.seed['people'][:3]
    pub, shifts = issued(h)
    configure_urgent(h)
    prepare(h, pub, shifts[0], 'replace')
    alone = prepare(h, pub, shifts[1])['change']['id']
    draft = send(h, pub)
    for action, who in back:
        draft = h.lifecycle(h.detail(draft)['workspace'], action, who)['workspace']
    if edit in {'person', 'other-session'}:
        place(h, draft, *((shifts[0], two) if edit == 'person' else (shifts[1], one)), 'Agreed with this person')
    comes = three
    if edit == 'prepared-again':
        h.command('coordinator', 'publication.change.undo', {'change_id': alone, 'reason': 'Somebody else comes'}, target=pub,
                  revision=pending(h, pub)['workspace']['revision'])
        comes, alone = one, prepare(h, pub, shifts[1], person_id=one)['change']['id']

    def send_alone():
        return h.command('coordinator', 'publication.changes.submit', {'change_ids': [alone], 'urgency': 'urgent', 'reason': 'Urgent cover'},
                         target=pub, revision=pending(h, pub)['workspace']['revision'])['workspace']
    urgent = send_alone()
    if edit == 'sent-alone-twice':
        h.lifecycle(urgent, 'reopen')
        urgent = send_alone()
    new = h.lifecycle(approved(h, urgent), 'publish')['publication_id']
    assert on(h, new) == [{one}, {two, comes}]
    waits = only(pending(h, new)['changes'])
    if edit in {'person', 'other-session'}:
        assert (waits['status'], waits['ended']['code']) == ('withdrawn', 'edited')
        return
    assert (waits['status'], waits['send_again'], waits['ended']['code']) == ('draft', True, None)
    assert [title for _, title, _ in overtaken_notice(h, new)] == ['Send your changes again']
    final = h.lifecycle(approved(h, send(h, new)), 'publish')['publication_id']
    assert on(h, final) == [{three}, {two, comes}]


def seat(h, pub, start, person_id):
    row = next(row for row in sessions(h, pub) if row['start'] == start)
    return next(p for p in row['participants'] if p['person_id'] == person_id)


def sent_overtaken_and_sent_again(h, pub):
    """The waiting change was sent; another publication came first; it is sent again and published."""
    send(h, pub)
    new = h.publish(h.workspace('Another change', base=pub))['publication_id']
    assert only(pending(h, new)['changes'])['send_again']
    return h.lifecycle(approved(h, send(h, new)), 'publish')['publication_id']


@both_databases
@pytest.mark.parametrize('kind', ['replace', 'add'])
def test_whoever_comes_has_their_own_reason_and_overtime_after_the_change_was_sent_again(h, kind):
    """#4985: a typed reason and overtime belong to the person they were given for. Carrying the change on keeps that."""
    first, _, new = h.seed['people'][:3]
    start, end = '2026-10-04T08:00:00+02:00', '2026-10-04T12:00:00+02:00'
    h.command('coordinator', 'availability.record', {'person_id': first, 'start': start, 'end': end, 'kind': 'actual_absence',
                                                     'private_reason': 'Synthetic leave'})
    w = fast_shift(h, fast_workspace(h), start, end, people=[{'person_id': first, 'start': start, 'end': end, 'overtime': True}])
    pub = fast_publish(h, w['workspace'])['publication_id']
    shift = only(sessions(h, pub))
    assert shift['participants'][0]['overtime'] and shift['participants'][0]['override_reason']
    prepare(h, pub, shift, kind)
    final = sent_overtaken_and_sent_again(h, pub)
    came = seat(h, final, shift['start'], new)
    assert (came['participation'], came['overtime'], came['override_reason'], came['source']) == ('staff', False, None, 'manual')
    if kind == 'add':
        stays, was = seat(h, final, shift['start'], first), shift['participants'][0]
        assert all(stays[key] == was[key] for key in ('participation', 'overtime', 'override_reason', 'source', 'source_actor_id'))
    else:
        assert on(h, final) == [{new}]


@both_databases
def test_whoever_replaces_a_trainee_has_their_own_role_after_the_change_was_sent_again(h):
    pub, shift, _ = own_role.supervised(h, new='colleague')
    trainee = next(p for p in shift['participants'] if p['participation'] == 'trainee')
    made = prepare(h, pub, shift, 'replace', assignment_id=trainee['id'])['change']
    assert made['role'] == 'staff'
    came = seat(h, sent_overtaken_and_sent_again(h, pub), shift['start'], h.seed['people'][2])
    assert (came['participation'], came['supervisor_person_id']) == ('staff', None)


def two_sides(h):
    """A trainee who works overtime under a named supervisor, and the next day an ordinary colleague beside the same supervisor."""
    typ = h.configure('assignment_types', {'name': 'Paired duty', 'starts_on': '2020-01-01', 'definition': {
        'requirements': [{'minimum': 2}], 'supervision': {'trainee_category_ids': [h.seed['trainee_category']],
            'capability_id': h.seed['supervisor_capability'], 'trainees_per_supervisor': 1, 'require_pairing': True}}})['record']['id']
    trainee, supervisor, colleague = h.seed['people'][:3]
    h.command('coordinator', 'membership.create', {'person_id': trainee, 'category_id': h.seed['trainee_category'], 'starts_on': '2020-01-01'})
    with transaction(h.app.state.engine, write=True) as db:
        for grant in db.scalars(select(m.CapabilityGrant).where(m.CapabilityGrant.person_id == colleague,
                m.CapabilityGrant.capability_id == h.seed['supervisor_capability'])):
            grant.revoked = True
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    w = fast_workspace(h)
    for day, people in ((4, [{'person_id': trainee, 'participation': 'trainee', 'overtime': True, 'supervisor_person_id': supervisor},
                             {'person_id': supervisor}]), (5, [{'person_id': colleague}, {'person_id': supervisor}])):
        start, end = f'2026-10-0{day}T08:00:00+02:00', f'2026-10-0{day}T12:00:00+02:00'
        w = fast_shift(h, w, start, end, typ=typ, people=[{**p, 'start': start, 'end': end} for p in people])['workspace']
    pub = fast_publish(h, w)['publication_id']
    return pub, *sorted(sessions(h, pub), key=lambda row: row['start'])


def in_list(h, pub):
    """Everything the list's own draft holds about its sessions and people, but for ids, versions and moments."""
    def said(row, *without):
        return {key: value for key, value in row.items() if key not in {'id', 'revision', 'created_at', 'workspace_id', *without}}
    return [said(row, 'participants') | {'participants': sorted((said(p, 'shift_id', 'source_at') for p in row['participants']),
                                                                key=lambda p: p['person_id'])}
            for row in sorted(h.detail(pending(h, pub)['workspace'])['shifts'], key=lambda row: row['start'])]


@both_databases
@pytest.mark.parametrize('kind', ['swap', 'move', 'replace', 'add'])
@pytest.mark.parametrize('comes', ['colleague', 'trainee'], ids=['to-the-trainees-side', 'to-the-colleagues-side'])
def test_a_carried_change_is_the_same_as_one_made_fresh(h, kind, comes):
    """Compared with the change made again on the new publication, whatever the rule for role, overtime and supervisor is."""
    pub, *sides = two_sides(h)
    trainee, supervisor, colleague = h.seed['people'][:3]
    (left, leaves), (right, person) = [(sides[0], trainee), (sides[1], colleague)][::1 if comes == 'colleague' else -1]
    place = {row['id']: {p['person_id']: p['id'] for p in row['participants']} for row in sides}
    values = {'person_id': person if kind in {'replace', 'add'} else None}
    if kind == 'replace':
        values['assignment_id'] = place[left['id']][leaves]
    if kind in {'replace', 'add'} and comes == 'trainee':
        values['supervisor_person_id'] = supervisor
    if kind in {'swap', 'move'}:
        # `person` comes from the other side to this one.
        values.update(assignment_id=place[right['id']][person], target_shift_id=left['id'])
    if kind == 'swap':
        values['target_assignment_id'] = place[left['id']][leaves]
    prepare(h, pub, right if kind in {'swap', 'move'} else left, kind, **values)
    first = in_list(h, pub)
    new = h.publish(h.workspace('Another change', base=pub))['publication_id']
    change = only(pending(h, new)['changes'])
    assert (change['status'], change['ended']['code']) == ('draft', None)
    carried = in_list(h, new)
    assert carried == first
    h.command('coordinator', 'publication.change.undo', {'change_id': change['id'], 'reason': 'Make it again'}, target=new,
              revision=pending(h, new)['workspace']['revision'])
    assert in_list(h, new) != carried
    # The list never hands out the typed reason.
    again = {key: change[key] for key in PublicationChangeInput.model_fields if change.get(key)} | {'reason': 'Arrange cover'}
    h.command('coordinator', 'publication.change', again, target=new, revision=pending(h, new)['workspace']['revision'])
    assert in_list(h, new) == carried


def supervised_duty(h):
    """Ann, a trainee, under Sue, with Bea beside them; nobody is on the duty of the next day yet. Cy is a trainee, too."""
    ann, sue, bea = h.seed['people'][:3]
    cy = h.configure('people', {'display_name': 'Synthetic Cy'}, role='coordinator')['record']['id']
    typ = h.configure('assignment_types', {'name': 'Supervised duty', 'starts_on': '2020-01-01', 'definition': {
        'requirements': [], 'supervision': {'trainee_category_ids': [h.seed['trainee_category']],
            'capability_id': h.seed['supervisor_capability'], 'trainees_per_supervisor': 2, 'require_pairing': False}}})['record']['id']
    for trainee in (ann, cy):
        h.command('coordinator', 'membership.create', {'person_id': trainee, 'category_id': h.seed['trainee_category'], 'starts_on': '2020-01-01'})
    w = fast_workspace(h)
    for day, people in ((4, [{'person_id': ann, 'participation': 'trainee', 'supervisor_person_id': sue}, {'person_id': sue}, {'person_id': bea}]),
                        (5, [])):
        start, end = f'2026-10-0{day}T08:00:00+02:00', f'2026-10-0{day}T12:00:00+02:00'
        w = fast_shift(h, w, start, end, typ=typ, people=[{**p, 'start': start, 'end': end} for p in people])['workspace']
    pub = fast_publish(h, w)['publication_id']
    return dict(ann=ann, sue=sue, bea=bea, cy=cy), pub, *sorted(sessions(h, pub), key=lambda row: row['start'])


@both_databases
@pytest.mark.parametrize('kind, chosen, there, ends', [
    ('move', None, ['bea'], None),                      # nobody on the other duty may supervise Ann
    ('replace', 'bea', ['sue', 'bea'], None),           # chosen, and still there
    ('replace', 'bea', ['bea'], None),                  # chosen; the published one has gone
    ('replace', 'bea', ['sue'], 'supervisor_left'),     # chosen, and gone
    ('replace', None, ['bea'], None),                   # nobody named
], ids=['move-nobody-there', 'replace-chosen', 'replace-chosen-other-gone', 'replace-chosen-gone', 'replace-nobody-named'])
def test_a_supervisor_is_the_one_a_fresh_change_would_have(h, kind, chosen, there, ends):
    who, pub, first, second = supervised_duty(h)
    values = ({'person_id': None, 'target_shift_id': second['id']} if kind == 'move' else
              {'person_id': who['cy'], **({'supervisor_person_id': who[chosen]} if chosen else {})})
    ann = next(p for p in first['participants'] if p['person_id'] == who['ann'])
    prepare(h, pub, first, kind, assignment_id=ann['id'], **values)
    # Published meanwhile: `there` are on the first duty, and the first of them supervises Ann.
    draft = h.workspace('Another change', base=pub)
    duty = next(row for row in h.detail(draft)['shifts'] if row['start'] == first['start'])
    span = {key: duty[key] for key in ('start', 'end')}
    draft = h.command('coordinator', 'shift.update', {'workspace_id': draft['id'], 'shift_id': duty['id'], **span,
        **{key: duty[key] for key in ('assignment_type_id', 'location_id', 'service_ids', 'attributes')},
        'participants': [{'person_id': who['ann'], 'participation': 'trainee', 'supervisor_person_id': who[there[0]], **span},
                         *({'person_id': who[name], **span} for name in there)]}, revision=h.detail(draft)['workspace']['revision'])['workspace']
    new = h.publish(draft)['publication_id']
    assert seat(h, new, first['start'], who['ann'])['supervisor_person_id'] == who[there[0]]
    change = only(pending(h, new)['changes'])
    now = {row['start']: row for row in sessions(h, new)}
    fresh = {'kind': kind, 'shift_id': now[first['start']]['id'], 'reason': 'Arrange cover', **values,
             'assignment_id': seat(h, new, first['start'], who['ann'])['id'],
             **({'target_shift_id': now[second['start']]['id']} if kind == 'move' else {})}
    if ends:
        assert (change['status'], change['ended']['code']) == ('withdrawn', ends)
        reply = h.command('coordinator', 'publication.change', fresh, target=new, revision=pending(h, new)['workspace']['revision'], status=422)
        assert reply['error']['code'] == 'SUPERVISOR_SELECTION_INVALID'
        return
    assert change['status'] == 'draft'
    carried_list = in_list(h, new)
    h.command('coordinator', 'publication.change.undo', {'change_id': change['id'], 'reason': 'Make it again'}, target=new,
              revision=pending(h, new)['workspace']['revision'])
    h.command('coordinator', 'publication.change', fresh, target=new, revision=pending(h, new)['workspace']['revision'])
    assert carried_list == in_list(h, new)
    came = next(p for row in carried_list for p in row['participants'] if p['person_id'] == who['ann' if kind == 'move' else 'cy'])
    assert came['supervisor_person_id'] == (who[chosen] if chosen else None)


def to_a_duty_with(h, kind, *there):
    """Ann, a trainee under Sue, moves to the next day's duty or swaps with Dee there; `there` are on that duty. Returns who is
    who, the publication, the values of the change and what publishes that duty with others on it."""
    who = dict(zip(('ann', 'sue', 'bea'), h.seed['people'][:3]))
    with transaction(h.app.state.engine, write=True) as db:
        who['dee'] = own_colleague(db, h, 'Synthetic Dee')
    typ = h.configure('assignment_types', {'name': 'Supervised duty', 'starts_on': '2020-01-01', 'definition': {
        'requirements': [], 'supervision': {'trainee_category_ids': [h.seed['trainee_category']],
            'capability_id': h.seed['supervisor_capability'], 'trainees_per_supervisor': 2, 'require_pairing': False}}})['record']['id']
    h.command('coordinator', 'membership.create', {'person_id': who['ann'], 'category_id': h.seed['trainee_category'], 'starts_on': '2020-01-01'})
    w = fast_workspace(h)
    for day, people in ((4, [{'person_id': who['ann'], 'participation': 'trainee', 'supervisor_person_id': who['sue']}, {'person_id': who['sue']}]),
                        (5, [{'person_id': who[name]} for name in ('dee', *there)])):
        start, end = f'2026-10-0{day}T08:00:00+02:00', f'2026-10-0{day}T12:00:00+02:00'
        w = fast_shift(h, w, start, end, typ=typ, people=[{**p, 'start': start, 'end': end} for p in people])['workspace']
    pub = fast_publish(h, w)['publication_id']

    def values(at):
        first, second = sorted(sessions(h, at), key=lambda row: row['start'])
        return {'kind': kind, 'shift_id': first['id'], 'assignment_id': seat(h, at, first['start'], who['ann'])['id'], 'target_shift_id': second['id'],
                'reason': 'Arrange cover', **({'target_assignment_id': seat(h, at, second['start'], who['dee'])['id']} if kind == 'swap' else {})}

    def publish_with(*now):
        draft = h.workspace('Another change', base=pub)
        duty = max(h.detail(draft)['shifts'], key=lambda row: row['start'])
        span = {key: duty[key] for key in ('start', 'end')}
        return h.publish(h.command('coordinator', 'shift.update', {'workspace_id': draft['id'], 'shift_id': duty['id'], **span,
            **{key: duty[key] for key in ('assignment_type_id', 'location_id', 'service_ids', 'attributes')},
            'participants': [{'person_id': who[name], **span} for name in ('dee', *now)]},
            revision=h.detail(draft)['workspace']['revision'])['workspace'])['publication_id']
    return who, pub, values, publish_with


def own_colleague(db, h, name):
    person = m.Person(organisation_id=h.seed['organisation_id'], display_name=name)
    db.add(person)
    db.flush()
    since = {'person_id': person.id, 'department_id': h.seed['department_id'], 'starts_on': date(2020, 1, 1)}
    db.add(m.Membership(category_id=h.seed['category'], **since))
    db.add_all(m.Eligibility(service_id=service, **since) for service in h.seed['services'])
    db.add(m.CapabilityGrant(capability_id=h.seed['capability'], granted_by=h.seed['identities']['credentialer'], evidence='Synthetic qualification', **since))
    db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    return person.id


def change(h, pub, values, status=200, **more):
    listed = pending(h, pub)['workspace']
    return h.command('coordinator', 'publication.change', {**values, **more}, target=pub, revision=listed['revision'] if listed else None, status=status)


@both_databases
@pytest.mark.parametrize('kind', ['swap', 'move'])
@pytest.mark.parametrize('now, ends', [(['sue', 'bea'], None), (['sue'], 'supervisor_left'), (['sue', 'bea', 'may no longer'], 'supervisor_unable')],
                         ids=['there', 'gone', 'may-no-longer'])
def test_the_supervisor_chosen_for_a_swap_or_move_stays_or_the_change_ends(h, kind, now, ends):
    who, pub, values, publish_with = to_a_duty_with(h, kind, 'sue', 'bea')
    asked = change(h, pub, values(pub), status=409)['error']
    assert asked['code'] == 'SUPERVISOR_CHOICE_REQUIRED'
    change(h, pub, values(pub), supervisors={who['ann']: who['bea']})
    if 'may no longer' in now:
        with transaction(h.app.state.engine, write=True) as db:
            for grant in db.scalars(select(m.CapabilityGrant).where(m.CapabilityGrant.person_id == who['bea'],
                    m.CapabilityGrant.capability_id == h.seed['supervisor_capability'])):
                grant.revoked = True
            db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    new = publish_with(*(name for name in now if name in who))
    waits = only(pending(h, new)['changes'])
    assert (waits['status'], waits['ended']['code']) == ('withdrawn' if ends else 'draft', ends)
    if ends:
        assert waits['ended']['message'] == ENDINGS[ends]
    else:
        assert came(waits, who['ann']) == ('trainee', who['bea'], False)


def came(listed, person):
    return next((row['role'], row['supervisor_person_id'], row.get('supervisor_open', False)) for row in listed['joined'] if row['person_id'] == person)


@both_databases
@pytest.mark.parametrize('kind', ['swap', 'move'])
def test_where_several_may_supervise_by_now_nobody_is_named_and_the_planner_chooses_before_sending(h, kind):
    who, pub, values, publish_with = to_a_duty_with(h, kind, 'sue')
    assert came(change(h, pub, values(pub))['change'], who['ann']) == ('trainee', who['sue'], False)
    new = publish_with('sue', 'bea')
    waits = only(pending(h, new)['changes'])
    assert waits['status'] == 'draft' and came(waits, who['ann']) == ('trainee', None, True)
    revision = pending(h, new)['workspace']['revision']
    refused = h.command('coordinator', 'publication.changes.submit', {'reason': 'Review the change'}, target=new, revision=revision, status=409)
    assert (refused['error']['code'], refused['error']['details']) == ('SUPERVISOR_NOT_CHOSEN', {'change_ids': [waits['id']]})
    h.command('coordinator', 'publication.change.undo', {'change_id': waits['id'], 'reason': 'Make it again'}, target=new, revision=revision)
    assert change(h, new, values(new), status=409)['error']['code'] == 'SUPERVISOR_CHOICE_REQUIRED'
    assert came(change(h, new, values(new), supervisors={who['ann']: who['bea']})['change'], who['ann']) == ('trainee', who['bea'], False)
    assert send(h, new)['status'] == 'submitted'


@both_databases
@pytest.mark.parametrize('kind', ['swap', 'move'])
def test_the_only_one_who_may_supervise_by_now_is_named_when_nobody_was_chosen(h, kind):
    who, pub, values, publish_with = to_a_duty_with(h, kind, 'sue')
    change(h, pub, values(pub))
    waits = only(pending(h, publish_with('bea'))['changes'])
    assert waits['status'] == 'draft' and came(waits, who['ann']) == ('trainee', who['bea'], False)


def led_duty(h, chosen=True):
    """Old leads a duty and supervises Ann there; Bea is on it, too, and New is not. Returns who is who, the publication, its
    duty and what publishes the duty with other people. `chosen`: a planner chose the trainees' role, not only their rank."""
    who = {'old': h.seed['people'][0], 'new': colleague(h, 'Synthetic New'), 'bea': colleague(h, 'Synthetic Bea'),
           **{name: colleague(h, 'Synthetic ' + name, supervises=False, trainee=name in {'ann', 'cy'}) for name in ('ann', 'cy', 'dee')}}
    typ = duty_type(h, per_supervisor=2)
    activate(h, proposal(h, [line(typ, [who['old'], who['new'], who['bea']])]))

    def people(*names, **under):
        return [{'person_id': who[name], 'start': FIRST[0], 'end': FIRST[1], 'team_lead': name == 'old',
                 **({'participation': 'trainee' if chosen else 'staff', 'supervisor_person_id': who[under[name]]} if name in under else {})}
                for name in (*names, *under)]
    pub, duty = published(h, typ, *people('old', 'bea', ann='old'))

    def publish_with(*names, **under):
        draft = h.workspace('Another change', base=pub)
        kept = {key: duty[key] for key in ('assignment_type_id', 'location_id', 'service_ids', 'attributes', 'start', 'end')}
        return h.publish(h.command('coordinator', 'shift.update', {'workspace_id': draft['id'], 'shift_id': only(h.detail(draft)['shifts'])['id'],
            **kept, 'participants': people(*names, **under)}, revision=h.detail(draft)['workspace']['revision'])['workspace'])['publication_id']
    return who, pub, duty, publish_with


@both_databases
@pytest.mark.parametrize('names, under, ends', [
    (['old', 'bea', 'dee'], {'ann': 'old'}, None),
    (['old', 'dee'], {'ann': 'old'}, 'handover_changed'),
    (['old', 'bea'], {}, 'handover_changed'),
    (['old', 'bea'], {'ann': 'bea'}, 'handover_changed'),
    (['old', 'bea'], {'ann': 'old', 'cy': 'old'}, 'handover_changed'),
], ids=['somebody-else-joined', 'who-was-to-lead-left', 'the-trainee-left', 'the-trainee-has-another', 'one-more-trainee'])
def test_a_carried_replacement_hands_over_as_planned_or_ends(h, names, under, ends):
    who, pub, duty, publish_with = led_duty(h)
    list_ = h.command('coordinator', 'publication.changes.prepare', {'reason': 'Prepare a change'}, target=pub)['workspace']
    made = replace(h, pub, duty, who['old'], who['new'], list_, lead=who['bea'], pairs={who['ann']: who['new']})
    assert roles(h, made['workspace']) == {who['new']: (False, None), who['bea']: (True, None), who['ann']: (False, who['new'])}
    new = publish_with(*names, **under)
    waits = only(pending(h, new)['changes'])
    assert (waits['status'], waits['ended']['code']) == ('withdrawn' if ends else 'draft', ends)
    if ends:
        assert waits['ended']['message'] == ENDINGS[ends]
        return
    assert waits['handover'] == made['change']['handover']
    held = in_list(h, new)
    assert roles(h, pending(h, new)['workspace']) == {**roles(h, made['workspace']), who['dee']: (False, None)}
    h.command('coordinator', 'publication.change.undo', {'change_id': waits['id'], 'reason': 'Make it again'}, target=new,
              revision=pending(h, new)['workspace']['revision'])
    replace(h, new, only(sessions(h, new)), who['old'], who['new'], pending(h, new)['workspace'], lead=who['bea'], pairs={who['ann']: who['new']})
    assert in_list(h, new) == held, 'the same as one made fresh'


@both_databases
@pytest.mark.parametrize('kind', ['absence', 'supervise'])
@pytest.mark.parametrize('names, under, ends', [
    (['old', 'bea', 'dee'], {'ann': 'old'}, None),
    (['old', 'dee'], {'ann': 'old'}, {'absence': 'handover_changed', 'supervise': 'supervisor_left'}),
    (['old', 'bea'], {}, {'absence': 'handover_changed', 'supervise': 'person_left'}),
    (['old', 'bea'], {'ann': 'bea'}, {'absence': 'handover_changed', 'supervise': 'handover_changed'}),
    (['old', 'bea', 'may no longer'], {'ann': 'old'}, {'absence': None, 'supervise': 'supervisor_unable'}),
], ids=['somebody-else-joined', 'the-one-named-left', 'the-trainee-left', 'the-trainee-has-another', 'may-no-longer'])
@pytest.mark.parametrize('chosen', [True, False], ids=['trainee-by-choice', 'trainee-by-rank'])
def test_a_supervisor_named_for_a_trainee_who_stays_goes_on_as_one_made_fresh_or_ends(h, kind, names, under, ends, chosen):
    who, pub, duty, publish_with = led_duty(h, chosen)

    def values(at):
        row = only(sessions(h, at))
        if kind == 'supervise':
            return {'kind': kind, 'shift_id': row['id'], 'person_id': who['ann'], 'supervisor_person_id': who['bea'], 'reason': 'Somebody else'}
        return {'kind': kind, 'shift_id': row['id'], 'assignment_id': seat(h, at, row['start'], who['old'])['id'], 'absence_reason': 'sick',
                'reason': 'Reported sick', 'handover': {'supervisors': [{'trainee_person_id': who['ann'], 'supervisor_person_id': who['bea']}]}}
    change(h, pub, values(pub))
    if 'may no longer' in names:
        with transaction(h.app.state.engine, write=True) as db:
            for grant in db.scalars(select(m.CapabilityGrant).where(m.CapabilityGrant.person_id == who['bea'],
                    m.CapabilityGrant.capability_id == h.seed['supervisor_capability'])):
                grant.revoked = True
            db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    new = publish_with(*(name for name in names if name in who), **under)
    listed = pending(h, new)
    waits, code = only(listed['changes']), ends and ends[kind]
    assert (waits['status'], waits['ended']['code']) == ('withdrawn' if code else 'draft', code)
    if code:
        assert waits['ended']['message'] == ENDINGS[code]
        return
    assert roles(h, listed['workspace'])[who['ann']] == (False, who['bea'])
    held = in_list(h, new)
    h.command('coordinator', 'publication.change.undo', {'change_id': waits['id'], 'reason': 'Make it again'}, target=new,
              revision=listed['workspace']['revision'])
    change(h, new, values(new))
    assert in_list(h, new) == held


@both_databases
def test_a_replacement_that_says_nothing_about_a_trainee_who_came_meanwhile_ends(h):
    who, pub, duty, publish_with = led_duty(h)
    list_ = h.command('coordinator', 'publication.changes.prepare', {'reason': 'Prepare a change'}, target=pub)['workspace']
    replace(h, pub, duty, who['bea'], who['new'], list_)
    waits = only(pending(h, publish_with('old', 'bea', ann='bea'))['changes'])
    assert (waits['status'], waits['ended']) == ('withdrawn', {**waits['ended'], 'code': 'handover_open', 'message': ENDINGS['handover_open']})


@both_databases
def test_the_kept_change_of_a_reopened_draft_goes_on_after_the_other_was_undone(h):
    one, two, three = h.seed['people'][:3]
    pub, shifts = issued(h)
    undone = prepare(h, pub, shifts[0], 'replace')['change']['id']
    kept = prepare(h, pub, shifts[1])['change']['id']
    h.lifecycle(send(h, pub), 'reopen')
    h.command('coordinator', 'publication.change.undo', {'change_id': undone, 'reason': 'Not needed'}, target=pub,
              revision=pending(h, pub)['workspace']['revision'])
    new = h.publish(h.workspace('Another change', base=pub))['publication_id']
    change = only(pending(h, new)['changes'])
    assert (change['id'], change['status'], change['send_again']) == (kept, 'draft', True)
    (_, title, _) = only(overtaken_notice(h, new))
    assert title == 'Send your changes again'
    final = h.lifecycle(approved(h, send(h, new)), 'publish')['publication_id']
    assert on(h, final) == [{one}, {two, three}]


@both_databases
@pytest.mark.parametrize('twin', [False, True])
def test_a_session_with_a_waiting_change_can_be_removed(h, twin):
    """The removal was refused as long as the change was not sent, and the change could pass to a session at the same time."""
    one, two = h.seed['people'][:2]
    w = fast_shift(h, fast_workspace(h))['workspace']
    w = fast_shift(h, w, *(() if twin else ('2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00')), people=[two])['workspace']
    pub = fast_publish(h, w)['publication_id']
    source = next(row for row in sessions(h, pub) if row['participants'][0]['person_id'] == one)
    prepare(h, pub, source)
    w = h.detail(h.workspace('Without the session', base=pub))
    gone = next(row for row in w['shifts'] if row['participants'][0]['person_id'] == one)
    w = h.command('coordinator', 'shift.action', {'workspace_id': w['workspace']['id'], 'shift_ids': [gone['id']], 'action': 'remove',
                  'reason': 'Not needed'}, revision=w['workspace']['revision'])['workspace']
    new = h.publish(w)['publication_id']
    change = only(pending(h, new)['changes'])
    assert change['ended']['code'] == 'removed' and change['ended']['sessions'] == []
    assert on(h, new) == [{two}] and len(overtaken_notice(h, new)) == 1


@pytest.mark.postgres
def test_two_publications_at_one_moment_keep_one_and_carry_the_other(pg):
    h = pg
    two, three = h.seed['people'][1:3]
    pub, shifts = issued(h)
    swap = prepared_swap(h, pub, shifts[0])
    prepare(h, pub, shifts[0])
    change = approved(h, send(h, pub))
    start = threading.Barrier(2)

    def publish(workspace):
        start.wait()
        return h.client('coordinator').post('/api/commands', headers={'idempotency-key': str(uuid4())}, json={
            'kind': 'workspace.publish', 'target_id': workspace['id'], 'expected_revision': workspace['revision'],
            'payload': {'reason': 'Publish now'}})
    with ThreadPoolExecutor(max_workers=2) as pool:
        by_swap, by_change = pool.map(publish, (swap, change))
    assert sorted((by_swap.status_code, by_change.status_code)) in ([200, 409], [200, 422]), (by_swap.text, by_change.text)
    current = only([p for p in h.get('coordinator', '/api/publications')['publications'] if p['current']])
    if by_swap.status_code == 200:
        assert on(h, current['id']) == [{two}, {two}]
        waiting_change = only(pending(h, current['id'])['changes'])
        assert waiting_change['send_again'] and set(waiting_change['sessions'][0]['after_person_ids']) == {two, three}
    else:
        assert on(h, current['id']) == [{h.seed['people'][0], three}, {two}]
        assert not [c for c in pending(h, current['id'])['changes'] if c['status'] != 'withdrawn']
