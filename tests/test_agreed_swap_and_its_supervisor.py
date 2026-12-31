"""An agreed swap brings a trainee to a duty, and another change of the rota is published before it is: the supervisor whom both
people read stays while they may, else the next one is named and everybody hears it once, or the swap ends and says why."""
import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import swaps

from .test_agreed_swap_continuation import all_hear, newest, notices, sign_ins_stay  # noqa: F401
from .test_open_swaps import audience_ready
from .test_added_person_has_own_role import booked
from .test_own_role_after_swap_and_move import EARLIER, LATER, Department, told
from .test_reason_stays_with_its_person import SECOND, rota  # noqa: F401
from .unit_seed import fast_shift

ALL = ('staff_T', 'staff_P', 'approver')


def in_review(h, department, approved=False):
    """T comes to the second duty for P's, and S is named to supervise them there."""
    reply = department.between_colleagues()
    candidate = h.lifecycle(reply['workspace'], 'submit')['workspace']
    if approved:
        h.lifecycle(candidate, 'approve', 'approver')
    audience_ready(h)
    swap = {**reply['swap'], 'workspace_id': reply['workspace']['id']}
    assert department.stored(candidate)[1]['T'] == ('trainee', 'S', False)
    return swap, {role: len(notices(h, role)) for role in ALL}


def another_change(h, department, *there, worker=True):
    """Published first: other people beside P on the second duty. The two own parts in the swap stay as they are."""
    draft = h.workspace('Another change', base=department.publication)
    duty = next(row for row in h.detail(draft)['shifts'] if row['id'] and any(
        p['person_id'] == department.ids['P'] for p in row['participants']))
    span = {key: duty[key] for key in ('start', 'end')}
    department.publication = h.publish(h.command('coordinator', 'shift.update', {'workspace_id': draft['id'], 'shift_id': duty['id'], **span,
        **{key: duty[key] for key in ('assignment_type_id', 'location_id', 'service_ids', 'attributes')},
        'participants': [{'person_id': department.ids[name], **span} for name in ('P', *there)]},
        revision=h.detail(draft)['workspace']['revision'])['workspace'])['publication_id']
    if worker:
        audience_ready(h)


def heard(h, before):
    """The titles that each of them got since."""
    return {role: [item['title'] for item in notices(h, role)[:len(notices(h, role)) - count]] for role, count in before.items()}


@pytest.mark.parametrize('approved', [False, True], ids=['in review', 'approved'])
def test_the_next_supervisor_is_named_and_everybody_hears_it_once(rota, approved):  # noqa: F811
    """The named one is off the duty now. An approval given for the other pair does not count for this one."""
    department = Department(rota, further=LATER, places=1).publish()
    swap, before = in_review(rota, department, approved)
    another_change(rota, department, 'R')
    now = newest(rota, swap['id'])
    assert now['id'] != swap['id'] and now['status'] == 'reviewing'
    candidate = rota.detail(now['workspace_id'])['workspace']
    assert candidate['status'] == 'submitted' and department.stored(candidate)[1]['T'] == ('trainee', 'R', False)
    assert heard(rota, before) == dict.fromkeys(ALL, ['Swap: supervisor changed'])
    assert told(rota, department, now) == dict.fromkeys(('staff_T', 'staff_P', 'approver', 'the change'), [('T', 'R')])
    candidate = rota.lifecycle(candidate, 'approve', 'approver')['workspace']
    assert rota.lifecycle(candidate, 'publish')['workspace']['status'] == 'published'


@pytest.mark.parametrize('approved', [False, True], ids=['in review', 'approved'])
def test_the_swap_ends_with_the_true_reason_when_nobody_there_may_supervise(rota, approved):  # noqa: F811
    department = Department(rota, places=1).publish()
    swap, before = in_review(rota, department, approved)
    another_change(rota, department)
    now = newest(rota, swap['id'])
    assert now['status'] == 'withdrawn' and rota.detail(swap['workspace_id'])['workspace']['archived_at']
    assert heard(rota, before) == {'staff_T': ['Your swap ended'], 'staff_P': ['Your swap ended'], 'approver': ['A swap ended']}
    all_hear(rota, swaps.NO_SUPERVISOR, about='staff_T', roles=ALL)


@pytest.mark.parametrize('approved', [False, True], ids=['in review', 'approved'])
def test_the_named_supervisor_stays_although_another_would_be_named_today(rota, approved):  # noqa: F811
    department = Department(rota, further=EARLIER, places=1, there=('P', 'S')).publish()
    swap, before = in_review(rota, department, approved)
    another_change(rota, department, 'S', 'R')
    now = newest(rota, swap['id'])
    assert now['id'] != swap['id'] and now['status'] == 'reviewing'
    assert department.stored(rota.detail(now['workspace_id'])['workspace'])[1]['T'] == ('trainee', 'S', False)
    assert heard(rota, before) == dict.fromkeys(ALL, ['Swap needs approval again'] if approved else [])
    with transaction(rota.app.state.engine) as db:
        assert 'supervisor' not in db.scalars(select(m.SwapEvent.action).where(m.SwapEvent.swap_id == now['id'])).all()


def test_each_real_change_of_the_supervisor_is_said_once(rota):  # noqa: F811
    department = Department(rota, further=LATER, places=1).publish()
    swap, before = in_review(rota, department)
    another_change(rota, department, 'R')
    another_change(rota, department, 'S')
    now = newest(rota, swap['id'])
    assert department.stored(rota.detail(now['workspace_id'])['workspace'])[1]['T'] == ('trainee', 'S', False)
    assert heard(rota, before) == dict.fromkeys(ALL, 2 * ['Swap: supervisor changed'])


def test_a_supervisor_who_is_back_before_the_change_is_made_anew_never_changed(rota):  # noqa: F811
    """Two publications before the worker looks: what counts is the name that both people read last."""
    department = Department(rota, further=LATER, places=1).publish()
    swap, before = in_review(rota, department)
    another_change(rota, department, 'R', worker=False)
    another_change(rota, department, 'S', 'R')
    now = newest(rota, swap['id'])
    assert now['status'] == 'reviewing'
    assert department.stored(rota.detail(now['workspace_id'])['workspace'])[1]['T'] == ('trainee', 'S', False)
    assert heard(rota, before) == dict.fromkeys(ALL, [])


def test_nobody_reads_why_the_supervisor_changed(rota):  # noqa: F811
    """The named supervisor is on leave and taken off the duty. The swap says that the supervisor changed, nothing more."""
    department = Department(rota, further=LATER, places=1).publish()
    swap, before = in_review(rota, department)
    duty = department.duties[1]
    rota.command('coordinator', 'availability.record', {'person_id': department.ids['S'], 'start': duty['start'], 'end': duty['end'],
                                                        'kind': 'recorded_leave', 'private_reason': 'Synthetic private cause'})
    another_change(rota, department, 'R')
    now = newest(rota, swap['id'])
    assert heard(rota, before) == dict.fromkeys(ALL, ['Swap: supervisor changed'])
    with transaction(rota.app.state.engine) as db:
        name = db.get(m.Person, department.ids['S']).display_name
    for role in ALL:
        said = [notices(rota, role)[0]['message'], *(str(event['reason']) for event in rota.get(role, '/api/swaps/' + now['id'])['events'])]
        assert swaps.SUPERVISOR_CHANGED in said, role
        assert not [text for text in said for word in ('leave', 'absen', 'private', name) if word.lower() in text.lower()], role


def beside_closed_sessions(h):
    """Two sessions of the same time, type and place as the second duty, closed again, with T still on them under R."""
    department = Department(h, further=LATER, places=1, there=('P', 'S'))
    w = department.draft
    duty = next(row for row in h.detail(w)['shifts'] if any(p['person_id'] == department.ids['P'] for p in row['participants']))
    for _ in range(2):
        made = fast_shift(h, w, *SECOND, typ=duty['assignment_type_id'], people=[
            booked(department.ids['T'], SECOND, participation='trainee', supervisor_person_id=department.ids['R']),
            booked(department.ids['R'], SECOND, participation='supervisor')])
        w = h.command('coordinator', 'shift.action', {'workspace_id': w['id'], 'shift_ids': [made['shift_id']], 'action': 'cancel',
                      'reason': 'Room not free'}, revision=made['workspace']['revision'])['workspace']
    department.draft = w
    department.publish()
    held = [row for row in department.duties if not row['cancelled']]
    assert len(department.duties) == 4 and len(held) == 2
    department.duties = held
    return department


def on_the_duty(h, department, workspace):
    """{who is on the second duty itself: the supervisor}, never on a closed session beside it."""
    [duty] = [row for row in h.detail(workspace)['shifts'] if not row['cancelled'] and any(
        p['person_id'] == department.ids['S'] or p['person_id'] == department.ids['R'] for p in row['participants'])
        and row['start'][:10] == department.duties[1]['start'][:10]]
    return {department.names[p['person_id']]: department.names[p['supervisor_person_id']] for p in duty['participants']}


def test_the_supervisor_of_a_closed_session_beside_the_duty_is_never_taken_for_the_one_named(rota):  # noqa: F811
    """What was read, what stays and what is said are about the very session of the swap."""
    department = beside_closed_sessions(rota)
    reply = department.between_colleagues()
    rota.lifecycle(reply['workspace'], 'submit')
    audience_ready(rota)
    shown = lambda ident: [(department.names[row['person_id']], department.names[row['supervisor_person_id']])
                           for row in rota.get('staff_T', '/api/swaps/' + ident)['swap']['supervision']]
    assert on_the_duty(rota, department, reply['workspace']) == {'S': None, 'T': 'S'} and shown(reply['swap']['id']) == [('T', 'S')]
    before = {role: len(notices(rota, role)) for role in ALL}
    another_change(rota, department, 'S', 'R')
    now = newest(rota, reply['swap']['id'])
    assert on_the_duty(rota, department, {'id': now['workspace_id']}) == {'S': None, 'R': None, 'T': 'S'} and shown(now['id']) == [('T', 'S')]
    assert heard(rota, before) == dict.fromkeys(ALL, [])
    another_change(rota, department, 'R')
    now = newest(rota, now['id'])
    assert on_the_duty(rota, department, {'id': now['workspace_id']}) == {'R': None, 'T': 'R'} and shown(now['id']) == [('T', 'R')]
    assert heard(rota, before) == dict.fromkeys(ALL, ['Swap: supervisor changed'])


def test_a_change_on_a_closed_session_beside_the_duty_does_not_ride_along_with_the_swap(rota):  # noqa: F811
    """Only the supervisor of who comes, on that very session, is not part of what the two agreed."""
    department = beside_closed_sessions(rota)
    reply = department.between_colleagues()
    with transaction(rota.app.state.engine, write=True) as db:
        seat = db.scalars(select(m.Assignment).join(m.Shift).where(m.Shift.workspace_id == reply['workspace']['id'],
            m.Shift.cancelled.is_(True), m.Assignment.person_id == department.ids['T'])).first()
        seat.supervisor_person_id = None
    refused = rota.lifecycle(rota.detail(reply['workspace'])['workspace'], 'submit', status=409)
    assert refused['error']['code'] == 'SWAP_CONTENT_CHANGED'
