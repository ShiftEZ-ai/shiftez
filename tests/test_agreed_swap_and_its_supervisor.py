"""An agreed swap brings a trainee to a duty, and another change of the rota is published before it is: the supervisor whom both
people read stays while they may, else the next one is named and everybody hears it once, or the swap ends and says why."""
import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import swaps

from .test_agreed_swap_continuation import all_hear, newest, notices, sign_ins_stay  # noqa: F401
from .test_open_swaps import audience_ready
from .test_own_role_after_swap_and_move import EARLIER, LATER, Department, told
from .test_reason_stays_with_its_person import rota  # noqa: F401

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
