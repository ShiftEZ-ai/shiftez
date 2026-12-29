"""Swap, Move, Resolve issues and swaps between colleagues: whoever comes to a duty has their own role and overtime there, by
rank and skills, and a trainee has a supervisor who may supervise them. Nobody takes over what was decided for another person."""
from datetime import timedelta
from itertools import permutations

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.errors import Problem
from apps.api.services import published_changes, supervisor_options, swaps
from apps.api.services.issues import issue_key
from packages.domain import validation
from packages.domain.participation import replaced_participants
from .governance_support import identity, transition
from .test_added_person_has_own_role import booked, codes, own_places
from .test_older_problems_stop import switch_older_problems
from .test_reason_stays_with_its_person import FIRST, SECOND, issued, manual_swaps, rota, send, undo  # noqa: F401
from .test_resolve_issues import issues, preview, resolve
from .unit_seed import fast_publish, fast_shift, fast_workspace

THIRD = '2026-10-08T08:00:00+02:00', '2026-10-08T12:00:00+02:00'
STAFF, SUPERVISOR, TRAINEE = ('staff', None, False), ('supervisor', None, False), ('trainee', 'S', False)


class Department:
    """T is a trainee under S, on overtime, on the first duty; P, who may not supervise, is on the second with S (and R)."""

    def __init__(self, h, second='paired', *, further=None, places=2, there=('P', 'S', 'R')):
        manual_swaps(h)
        self.h = h
        t, p, s = h.seed['people'][:3]
        h.command('coordinator', 'membership.create', {'person_id': t, 'category_id': h.seed['trainee_category'], 'starts_on': '2020-01-01'})
        self.ids = {'T': t, 'P': p, 'S': s}
        with transaction(h.app.state.engine, write=True) as db:
            for grant in db.scalars(select(m.CapabilityGrant).where(m.CapabilityGrant.person_id == p,
                                                                    m.CapabilityGrant.capability_id == h.seed['supervisor_capability'])):
                grant.revoked = True
            if further:
                self.ids['R'] = like(db, s, further)
            db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
        self.names = {person: name for name, person in self.ids.items()} | {None: None}
        paired = self.duty_type('Paired duty', places, supervision={
            'trainee_category_ids': [h.seed['trainee_category']], 'capability_id': h.seed['supervisor_capability'],
            'trainees_per_supervisor': 1, 'require_pairing': True})
        other = paired if second == 'paired' else self.duty_type('Ordinary duty', places)
        w = fast_shift(h, fast_workspace(h), *FIRST, typ=paired, people=[
            booked(t, FIRST, participation='trainee', supervisor_person_id=s, overtime=True),
            booked(s, FIRST, participation='supervisor')])['workspace']
        w = fast_shift(h, w, *SECOND, typ=other, people=[booked(self.ids[name], SECOND) for name in there if name in self.ids])['workspace']
        self.draft = w

    def duty_type(self, name, places, **definition):
        return self.h.configure('assignment_types', {'name': name, 'starts_on': '2020-01-01', 'definition': {
            'requirements': [{'minimum': places}], **definition}})['record']['id']

    def publish(self):
        self.publication, *self.duties = issued(self.h, fast_publish(self.h, self.draft)['publication_id'])
        return self

    def place(self, duty, name):
        return next(p['id'] for p in duty['participants'] if p['person_id'] == self.ids[name])

    def stored(self, workspace):
        with transaction(self.h.app.state.engine) as db:
            rows = {}
            for start, p in db.execute(select(m.Shift.start, m.Assignment).join(m.Assignment, m.Assignment.shift_id == m.Shift.id)
                                       .where(m.Shift.workspace_id == workspace['id']).order_by(m.Shift.start)):
                rows.setdefault(start, {})[self.names[p.person_id]] = (p.participation, self.names[p.supervisor_person_id], p.overtime)
            return list(rows.values())

    def shown(self, workspace):
        """The same with the role that people read and the check counts: where nobody chose one, "staff" is stored."""
        return [{self.names[person]: (p['participation'], self.names[p['supervisor_person_id']], p['overtime'])
                 for person, p in duty.items()} for duty in own_places(self.h, workspace)]

    # The three ways to swap; each returns the workspace that holds it and its check.
    def in_the_list(self, gives='T', takes='P', status=200, revision=None, **more):
        one, two = self.duties
        return self.h.command('coordinator', 'publication.change', {
            'kind': 'swap', 'shift_id': one['id'], 'assignment_id': self.place(one, gives), 'target_shift_id': two['id'],
            'target_assignment_id': self.place(two, takes), 'reason': 'Exchange two duties', **more},
            target=self.publication, revision=revision, status=status)

    def in_a_draft(self, gives='T', takes='P', status=200, **more):
        w = self.h.workspace(base=self.publication)
        one, two, *_ = sorted(self.h.detail(w)['shifts'], key=lambda row: row['start'])
        return self.h.command('coordinator', 'draft.swap', {
            'workspace_id': w['id'], 'first_assignment_id': self.place(one, gives), 'second_assignment_id': self.place(two, takes),
            'reason': 'Exchange two duties', **more}, revision=w['revision'], status=status)

    def between_colleagues(self, gives='T', takes='P', kind='exchange', status=200):
        """Offered, answered and agreed; `status` is what the first step that can refuse it says."""
        one, two = self.duties
        for name in (gives, takes):
            identity(self.h, 'staff_' + name, ['staff'], self.ids[name])
        giver, taker = 'staff_' + gives, 'staff_' + takes
        reply = self.h.command(giver, 'swap.offer', {
            'publication_id': self.publication, 'kind': kind, 'recipient_person_id': self.ids[takes], 'assignment_id': self.place(one, gives),
            'reason': 'Please take this', 'expires_at': (m.now() + timedelta(days=1)).isoformat()}, status=status)
        if status != 200:
            return reply
        if kind == 'give':
            row = transition(self.h, reply['swap'], 'accept', taker)['swap']
        else:
            row = transition(self.h, reply['swap'], 'counteroffer', taker, {'assignment_id': self.place(two, takes), 'reason': 'This one for it'})['swap']
        row = transition(self.h, row, 'confirm', giver)['swap']
        return transition(self.h, row, 'prepare', 'coordinator', {'reason': 'Prepare the change', 'urgency': 'routine'})


def like(db, person_id, new_id):
    """Another person with the ranks, clinics and skills of this one, under an id that sorts before or after theirs."""
    person = db.get(m.Person, person_id)
    db.add(m.Person(id=new_id, organisation_id=person.organisation_id, display_name='Fictional further supervisor'))
    db.flush()
    for model in (m.Membership, m.Eligibility, m.CapabilityGrant):
        for row in db.scalars(select(model).where(model.person_id == person_id)).all():
            db.add(model(**{key: getattr(row, key) for key in model.__table__.columns.keys()
                            if key not in {'id', 'person_id', 'created_at', 'updated_at', 'revision'}}, person_id=new_id))
    return new_id


EARLIER, LATER = '00000000-0000-4000-8000-000000000001', 'ffffffff-ffff-4fff-bfff-fffffffffffe'
WAYS = ['in_the_list', 'in_a_draft', 'between_colleagues']


@pytest.mark.parametrize('way', WAYS)
@pytest.mark.parametrize('second', ['paired', 'ordinary'])
def test_after_a_swap_each_has_their_own_role(rota, way, second):  # noqa: F811
    department = Department(rota, second).publish()
    reply = getattr(department, way)()
    paired = second == 'paired'
    assert codes(reply) == set()
    assert department.stored(reply['workspace']) == [
        {'P': STAFF, 'S': SUPERVISOR}, {'T': TRAINEE if paired else STAFF, 'S': STAFF}]


def test_a_duty_given_away_does_not_bring_its_role_along(rota):  # noqa: F811
    department = Department(rota).publish()
    reply = department.between_colleagues(kind='give')
    assert department.stored(reply['workspace']) == [{'P': STAFF, 'S': SUPERVISOR}, {'P': STAFF, 'S': STAFF}]


@pytest.mark.parametrize('second', ['paired', 'ordinary'])
def test_after_a_move_in_the_list_they_have_their_own_role(rota, second):  # noqa: F811
    department = Department(rota, second).publish()
    one, two = department.duties
    reply = rota.command('coordinator', 'publication.change', {
        'kind': 'move', 'shift_id': one['id'], 'assignment_id': department.place(one, 'T'), 'target_shift_id': two['id'],
        'reason': 'Needed on the other day'}, target=department.publication)
    assert department.shown(reply['workspace'])[1]['T'] == (TRAINEE if second == 'paired' else STAFF)


@pytest.mark.parametrize('second', ['paired', 'ordinary'])
def test_after_a_move_in_a_draft_they_have_their_own_role_and_no_lead(rota, second):  # noqa: F811
    department = Department(rota, second, places=3)
    one, two = sorted(rota.detail(department.draft)['shifts'], key=lambda row: row['start'])
    with transaction(rota.app.state.engine, write=True) as db:
        db.get(m.Assignment, department.place(one, 'T')).team_lead = True
    reply = rota.command('coordinator', 'draft.move', {
        'workspace_id': department.draft['id'], 'assignment_id': department.place(one, 'T'), 'target_shift_id': two['id'],
        'reason': 'Needed on the other day', **({'supervisor_person_id': department.ids['S']} if second == 'paired' else {})},
        revision=department.draft['revision'])
    assert department.shown(reply['workspace'])[1]['T'] == (TRAINEE if second == 'paired' else STAFF)
    with transaction(rota.app.state.engine) as db:
        assert not db.get(m.Assignment, department.place(one, 'T')).team_lead


@pytest.mark.parametrize('way', ['move', 'swap'])
@pytest.mark.parametrize('chosen', [True, False], ids=['chosen', 'by-rank'])
def test_a_role_chosen_against_their_rank_goes_along_in_a_draft(rota, way, chosen):  # noqa: F811
    """P is no trainee by rank. Where the planner made them one, that goes along with them to the other duty."""
    department = Department(rota)
    supervisor = department.ids['S']
    supervised = rota.detail(department.draft)['shifts'][0]['assignment_type_id']  # a supervisor is named only on such a duty
    draft = department.draft = fast_shift(rota, department.draft, *THIRD, typ=supervised, people=[booked(supervisor, THIRD)])['workspace']
    one, two, three = sorted(rota.detail(draft)['shifts'], key=lambda row: row['start'])
    if chosen:
        with transaction(rota.app.state.engine, write=True) as db:
            place = db.get(m.Assignment, department.place(two, 'P'))
            place.participation, place.supervisor_person_id = 'trainee', supervisor
    if way == 'move':
        reply = rota.command('coordinator', 'draft.move', {
            'workspace_id': draft['id'], 'assignment_id': department.place(two, 'P'), 'target_shift_id': three['id'],
            'reason': 'Needed on the other day', **({'supervisor_person_id': supervisor} if chosen else {})}, revision=draft['revision'])
    else:
        reply = rota.command('coordinator', 'draft.swap', {
            'workspace_id': draft['id'], 'first_assignment_id': department.place(one, 'T'), 'second_assignment_id': department.place(two, 'P'),
            'reason': 'Exchange two duties'}, revision=draft['revision'])
    assert department.shown(reply['workspace'])[2 if way == 'move' else 0]['P'] == (TRAINEE if chosen else STAFF)


@pytest.mark.parametrize('way', [*WAYS, 'moved in the list', 'moved in a draft'])
def test_the_overtime_of_a_place_never_hides_hours_from_a_mandatory_limit(rota, way):  # noqa: F811
    """T and P may each work four ordinary hours a week and do, on the third day; their other duty is overtime. The duty
    they come to is not, so it counts and nobody gets it."""
    for person in rota.seed['people'][:2]:
        rota.policy({'kind': 'max_hours', 'hours': 4, 'window': 'week', 'include_overtime': False}, {'person_id': person})
    department = Department(rota, 'ordinary', places=3 if way == 'moved in a draft' else 2)
    department.draft = fast_shift(rota, department.draft, *THIRD, people=[
        booked(department.ids[name], THIRD) for name in 'TP'])['workspace']
    one, two, _ = sorted(rota.detail(department.draft)['shifts'], key=lambda row: row['start'])
    with transaction(rota.app.state.engine, write=True) as db:
        db.get(m.Assignment, department.place(two, 'P')).overtime = True
    move = {'reason': 'Needed on the other day'}
    if way == 'moved in a draft':
        refused = rota.command('coordinator', 'draft.move', {
            **move, 'workspace_id': department.draft['id'], 'assignment_id': department.place(one, 'T'), 'target_shift_id': two['id']},
            revision=department.draft['revision'], status=422)
        assert refused['error']['code'] == 'MOVE_INVALID'
        return
    department.publish()
    department.duties = one, two = department.duties[:2]
    if way == 'in_a_draft':
        assert department.in_a_draft(status=422)['error']['code'] == 'SWAP_INVALID'
    elif way == 'between_colleagues':
        assert department.between_colleagues(kind='give', status=422)['error']['code'] == 'SWAP_INELIGIBLE'
    else:
        reply = department.in_the_list() if way == 'in_the_list' else rota.command('coordinator', 'publication.change', {
            **move, 'kind': 'move', 'shift_id': one['id'], 'assignment_id': department.place(one, 'T'), 'target_shift_id': two['id']},
            target=department.publication)
        assert codes(reply), 'the coordinator sees it before sending'
        assert send(rota, department.publication, reply, status=422)['error']['code'] == 'VALIDATION_FAILED'


def test_resolve_issues_gives_the_replacement_their_own_role(rota):  # noqa: F811
    department = Department(rota)
    rota.command('coordinator', 'availability.record', {
        'person_id': department.ids['T'], 'kind': 'recorded_leave', 'leave_type': 'Annual leave', 'start': '2026-10-06T00:00:00+02:00',
        'end': '2026-10-07T00:00:00+02:00', 'private_reason': 'Synthetic leave'})
    w = rota.lifecycle(rota.detail(department.draft)['workspace'], 'validate')['workspace']
    keys = [issue_key(f) for f in issues(rota, w, 'UNAVAILABLE')]
    plan = preview(rota, w, keys)
    assert [department.names[row['replacement_id']] for row in plan['plan']] == ['P']
    resolve(rota, w, 'replace', keys, plan['plan_hash'])
    assert department.stored(w)[0] == {'P': STAFF, 'S': SUPERVISOR}


def test_whoever_comes_to_the_place_of_a_supervisor_is_none_unless_they_may_be(rota):  # noqa: F811
    department = Department(rota, there=('P',), places=1).publish()
    reply = department.in_the_list('S', 'P')
    first, second = department.stored(reply['workspace'])
    assert first == {'P': STAFF, 'T': ('trainee', None, True)} and second == {'S': SUPERVISOR}
    assert 'SUPERVISION_PAIRING' in codes(reply)
    assert send(rota, department.publication, reply, status=422)['error']['code'] == 'VALIDATION_FAILED'
    assert department.in_a_draft('S', 'P', status=422)['error']['code'] == 'SWAP_INVALID'
    assert department.between_colleagues('S', 'P', kind='give', status=422)['error']['code'] == 'SWAP_INELIGIBLE'


@pytest.mark.parametrize('second', ['paired', 'ordinary'])
def test_a_supervisor_who_moves_away_leaves_their_trainee_without_one(rota, second):  # noqa: F811
    department = Department(rota, second, there=('P',), places=1).publish()
    one, two = department.duties
    reply = rota.command('coordinator', 'publication.change', {
        'kind': 'move', 'shift_id': one['id'], 'assignment_id': department.place(one, 'S'), 'target_shift_id': two['id'],
        'reason': 'Needed on the other day'}, target=department.publication)
    assert department.shown(reply['workspace']) == [
        {'T': ('trainee', None, True)}, {'P': STAFF, 'S': SUPERVISOR if second == 'paired' else STAFF}]
    assert 'SUPERVISION_PAIRING' in codes(reply)
    assert send(rota, department.publication, reply, status=422)['error']['code'] == 'VALIDATION_FAILED'


def test_a_trainee_goes_with_the_place_of_their_supervisor_to_another_who_may(rota):  # noqa: F811
    department = Department(rota, further=LATER, there=('R', 'P')).publish()
    reply = department.in_the_list('S', 'R')
    assert codes(reply) == set()
    assert department.stored(reply['workspace']) == [
        {'R': SUPERVISOR, 'T': ('trainee', 'R', True)}, {'S': SUPERVISOR, 'P': STAFF}]


@pytest.mark.parametrize('way', ['in_the_list', 'in_a_draft'])
def test_where_several_may_supervise_the_coordinator_chooses(rota, way):  # noqa: F811
    department = Department(rota, further=LATER).publish()
    swap, ids = getattr(department, way), department.ids
    error = swap(status=409)['error']
    assert error['code'] == 'SUPERVISOR_CHOICE_REQUIRED'
    assert [(row['person_id'], set(row['supervisor_person_ids'])) for row in error['details']['choices']] == [(ids['T'], {ids['S'], ids['R']})]
    assert swap(status=422, supervisors={ids['T']: ids['P']})['error']['code'] == 'SUPERVISOR_SELECTION_INVALID'
    assert swap(status=422, supervisors={ids['P']: ids['S']})['error']['code'] == 'SUPERVISOR_SELECTION_INVALID'
    reply = swap(supervisors={ids['T']: ids['R']})
    assert codes(reply) == set() and department.stored(reply['workspace'])[1]['T'] == ('trainee', 'R', False)
    if way == 'in_the_list':  # the list says it before the change is sent
        assert sorted(reply['change']['joined'], key=lambda row: row['role']) == [
            {'person_id': ids['P'], 'role': 'staff', 'supervisor_person_id': None},
            {'person_id': ids['T'], 'role': 'trainee', 'supervisor_person_id': ids['R']}]


@pytest.mark.parametrize('further', [EARLIER, LATER], ids=['earlier', 'later'])
def test_between_colleagues_the_same_supervisor_is_named_whatever_the_order(rota, further):  # noqa: F811
    department = Department(rota, further=further).publish()
    reply = department.between_colleagues()
    first = department.names[min(department.ids['S'], further)]
    assert department.stored(reply['workspace'])[1]['T'] == ('trainee', first, False)


def test_the_order_of_supervisors_is_attachment_then_fewest_trainees_then_id(monkeypatch):
    links = {'d': 'required', 'c': 'preferred'}
    monkeypatch.setattr(validation, 'attached_to', lambda *_: links)
    monkeypatch.setattr(validation, 'presence_intervals', lambda _: [(1, 2)])
    trainee = {'person_id': 't'}
    shift = {'participants': [trainee, {'person_id': 'u', 'supervisor_person_id': 'a'}]}
    for people in permutations('abcde'):
        assert supervisor_options.pick_order(None, shift, trainee, people) == list('dcbea')


def lost(h, department, name):
    """This person may no longer supervise, from now on."""
    with transaction(h.app.state.engine, write=True) as db:
        for grant in db.scalars(select(m.CapabilityGrant).where(m.CapabilityGrant.person_id == department.ids[name],
                                                                m.CapabilityGrant.capability_id == h.seed['supervisor_capability'])):
            grant.revoked = True
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1


def test_the_supervisor_named_for_a_swap_stays_while_they_may_whoever_else_comes(rota):  # noqa: F811
    department = Department(rota, further=LATER).publish()
    reply = department.between_colleagues()
    lost(rota, department, 'R')
    candidate = rota.lifecycle(rota.detail(reply['workspace'])['workspace'], 'submit')['workspace']
    assert department.stored(candidate)[1]['T'] == ('trainee', 'S', False)
    candidate = rota.lifecycle(rota.lifecycle(candidate, 'approve', 'approver')['workspace'], 'publish')['workspace']
    assert department.stored(candidate) == [{'P': STAFF, 'S': SUPERVISOR}, {'R': STAFF, 'T': TRAINEE, 'S': STAFF}]


def told(h, department, swap):
    """The supervisor each of the two and the approver read for this swap before it is approved, in Requests and at its address,
    and the one the approver reads in the change itself."""
    read = {}
    for role in ('staff_T', 'staff_P', 'approver'):
        listed = next(row for row in h.get(role, '/api/requests/all?limit=100')['items'] if row['id'] == swap['id'])
        opened = h.get(role, f"/api/requests/all?id={swap['id']}")['item']
        by_itself = h.get(role, f"/api/swaps/{swap['id']}")['swap']
        assert listed.get('supervision') == opened.get('supervision') == by_itself.get('supervision')
        read[role] = [(department.names[row['person_id']], department.names[row['supervisor_person_id']]) for row in listed.get('supervision') or []]
        assert all(row['person'] and row['supervisor'] for row in listed.get('supervision') or [])
    changed = h.get('approver', f"/api/workspaces/{swap['workspace_id']}")['change_diff']['sessions']
    read['the change'] = [(department.names[p['person_id']], department.names[p['supervisor_person_id']])
                          for row in changed for p in row['after']['participants'] if p['supervisor_person_id']]
    return read


def notices(h, swap, step):
    with transaction(h.app.state.engine) as db:
        return [(row.state, set(row.payload['person_ids'])) for row in db.scalars(select(m.Outbox).where(m.Outbox.kind == 'swap'))
                if row.payload['swap_id'] == swap['id'] and row.event_key.endswith(':' + step)]


@pytest.mark.parametrize('by', ['a coordinator', 'the system'])
def test_the_two_and_the_approver_read_who_supervises_before_the_approval(rota, by):  # noqa: F811
    """Nobody asked them whom they want. Another name later is read again, and the two are told."""
    department = Department(rota, further=LATER).publish()
    reply = department.between_colleagues()
    swap = {**reply['swap'], 'workspace_id': reply['workspace']['id']}
    candidate = rota.lifecycle(reply['workspace'], 'submit')['workspace']
    everybody = {'staff_T', 'staff_P', 'approver', 'the change'}
    assert told(rota, department, swap) == dict.fromkeys(everybody, [('T', 'S')])
    assert notices(rota, swap, 'supervisor') == []
    if by == 'the system':
        rota.lifecycle(candidate, 'approve', 'approver')
    lost(rota, department, 'S')
    if by == 'the system':
        with transaction(rota.app.state.engine, write=True) as db:
            swaps.automatically_publish(db, db.get(m.SwapRequest, swap['id']))
    else:
        rota.lifecycle(rota.lifecycle(candidate, 'reopen')['workspace'], 'submit')
    assert told(rota, department, swap) == dict.fromkeys(everybody, [('T', 'R')])
    assert notices(rota, swap, 'supervisor') == [('queued', {department.ids['T'], department.ids['P']})]


@pytest.mark.parametrize('when', ['submitted', 'approved', 'approved, published by the system'])
def test_a_supervisor_who_may_no_longer_is_replaced_without_asking_the_two_again(rota, when):  # noqa: F811
    department = Department(rota, further=LATER).publish()
    swap = department.between_colleagues()
    candidate = rota.lifecycle(swap['workspace'], 'submit')['workspace']
    if when != 'submitted':
        candidate = rota.lifecycle(candidate, 'approve', 'approver')['workspace']
    lost(rota, department, 'S')
    if when == 'approved, published by the system':
        with transaction(rota.app.state.engine, write=True) as db:
            swaps.automatically_publish(db, db.get(m.SwapRequest, swap['swap']['id']))
    else:
        action, role = ('approve', 'approver') if when == 'submitted' else ('publish', 'coordinator')
        rota.lifecycle(candidate, action, role, status=(409, 422))
        rota.lifecycle(rota.lifecycle(candidate, 'reopen')['workspace'], 'submit')
    candidate = rota.detail(candidate)['workspace']
    assert candidate['status'] == 'submitted' and department.stored(candidate)[1]['T'] == ('trainee', 'R', False)
    candidate = rota.lifecycle(rota.lifecycle(candidate, 'approve', 'approver')['workspace'], 'publish')['workspace']
    assert candidate['status'] == 'published'


@pytest.mark.parametrize('reason, code', [('rest', 'MIN_REST'), ('a rule', 'MAX_DUTIES'), ('leave', 'UNAVAILABLE'), ('unknown', None),
                                          ('rest, and the supervisor may no longer', 'MIN_REST')])
def test_a_publication_refused_for_another_reason_leaves_the_approval_alone(rota, monkeypatch, reason, code):  # noqa: F811
    """A trainee comes by the swap and somebody else could supervise them, too: still the approver is asked again only when the
    supervisor is what stops it. Where something else stops it as well it cannot be sent again, however often it is tried."""
    switch_older_problems(rota, True)  # the new limits are broken by the published rota already
    department = Department(rota, further=LATER).publish()
    swap = department.between_colleagues()
    candidate = rota.lifecycle(swap['workspace'], 'submit')['workspace']
    candidate = rota.lifecycle(candidate, 'approve', 'approver')['workspace']
    if reason.startswith('rest'):
        rota.policy({'kind': 'min_rest', 'hours': 48})
    if reason == 'a rule':
        rota.policy({'kind': 'max_duties', 'maximum': 1, 'window': 'week'})
    if reason == 'leave':
        duty = department.duties[1]
        rota.command('coordinator', 'availability.record', {'person_id': department.ids['T'], 'start': duty['start'], 'end': duty['end'],
                                                            'kind': 'actual_absence', 'private_reason': 'Synthetic leave'})
    if reason == 'unknown':
        def refuse(*args, **kwargs):
            raise Problem(409, 'PUBLICATION_REFUSED', 'Publication could not complete')
        monkeypatch.setattr(swaps, 'published', refuse)
    if 'supervisor' in reason:
        lost(rota, department, 'S')

    def kept():
        with transaction(rota.app.state.engine) as db:
            workspace = db.get(m.Workspace, candidate['id'])
            return (workspace.status, workspace.revision, workspace.content_revision, workspace.submitted_fingerprint,
                    list(db.scalars(select(m.ReviewDecision.id).where(m.ReviewDecision.workspace_id == workspace.id))))

    def sent():
        with transaction(rota.app.state.engine) as db:
            return {row.event_key.rsplit(':', 1)[-1] + ' ' + row.id for row in db.scalars(select(m.Outbox))}
    before, seats, outbox = kept(), department.stored(candidate), sent()
    attempts = 2 if 'supervisor' in reason else 1
    for _ in range(attempts):
        with transaction(rota.app.state.engine, write=True) as db:
            assert swaps.automatically_publish(db, db.get(m.SwapRequest, swap['swap']['id'])) == {}
    assert before[0] == 'approved' and kept() == before and department.stored(candidate) == seats
    after = rota.get('coordinator', '/api/swaps/' + swap['swap']['id'])
    assert [e['action'] for e in after['events']].count('publish_refused') == attempts and after['events'][-1]['action'] == 'publish_refused'
    assert after['swap']['publish_refusal']['code'] == ('VALIDATION_FAILED' if code else 'PUBLICATION_REFUSED')
    if code:
        assert code in {f['code'] for f in rota.lifecycle(candidate, 'publish', status=422)['error']['details']['findings']}
    assert [key.split()[0] for key in sent() - outbox] == ['publish_refused'] * attempts, 'one notice each time, and none about a new approval'


def test_a_new_attachment_to_somebody_else_there_sends_the_swap_back_once(rota):  # noqa: F811
    """The one named may still supervise, only not this trainee any more: no finding about supervision says so, and still the
    approver is asked again, with the pair that works."""
    department = Department(rota, further=LATER).publish()
    swap = department.between_colleagues()
    candidate = rota.lifecycle(swap['workspace'], 'submit')['workspace']
    candidate = rota.lifecycle(candidate, 'approve', 'approver')['workspace']
    rota.configure('mentorships', {'person_id': department.ids['T'], 'mentor_id': department.ids['R'], 'starts_on': '2026-10-01',
                                   'ends_on': '2026-11-01', 'strength': 'required'}, role='coordinator')
    refused = rota.lifecycle(candidate, 'publish', status=422)['error']
    stopped = {f['code'] for f in refused['details']['findings'] if f['severity'] == 'error'}
    assert 'ATTACHMENT_PAIRING' in stopped and not any(code.startswith('SUPERVIS') for code in stopped)
    with transaction(rota.app.state.engine, write=True) as db:
        assert swaps.automatically_publish(db, db.get(m.SwapRequest, swap['swap']['id']))
    candidate = rota.detail(candidate)['workspace']
    assert candidate['status'] == 'submitted' and department.stored(candidate)[1]['T'] == ('trainee', 'R', False)
    events = [e['action'] for e in rota.get('coordinator', '/api/swaps/' + swap['swap']['id'])['events']]
    assert events.count('supervisor') == 1 and 'publish_refused' not in events
    candidate = rota.lifecycle(rota.lifecycle(candidate, 'approve', 'approver')['workspace'], 'publish')['workspace']
    assert candidate['status'] == 'published'


def test_a_swap_ends_with_the_reason_when_nobody_may_supervise_any_more(rota):  # noqa: F811
    department = Department(rota).publish()
    candidate = rota.lifecycle(department.between_colleagues()['workspace'], 'submit')['workspace']
    lost(rota, department, 'S')
    candidate = rota.lifecycle(candidate, 'reopen')['workspace']
    error = rota.lifecycle(candidate, 'submit', status=422)['error']
    assert error['code'] == 'VALIDATION_FAILED' and 'SUPERVISION_PAIRING' in {f['code'] for f in error['details']['findings']}


def older_version(monkeypatch):
    """A change was stored with the role, overtime and supervisor of the place, and nobody asked who may supervise."""
    older = monkeypatch.context()
    patch = older.__enter__()
    patch.setattr(validation, 'joined_participants', lambda _, shift, replacements, *_roles: replaced_participants(shift['participants'], replacements))
    patch.setattr(swaps, 'joined_participants', lambda _, shift, replacements, *_roles: replaced_participants(shift['participants'], replacements))
    patch.setattr(supervisor_options, 'name_supervisors', lambda *_, **__: None)
    patch.setattr(published_changes, 'require_own_roles', lambda *_: None)
    patch.setattr(swaps, 'agreed_content', lambda _db, _publication, _row, shifts: swaps.semantic_content(shifts))
    return older


@pytest.mark.parametrize('stage', ['unsent', 'submitted', 'approved'])
def test_a_change_from_before_the_update_does_not_go_out_with_the_role_of_another(rota, monkeypatch, stage):  # noqa: F811
    department = Department(rota, 'ordinary').publish()
    older = older_version(monkeypatch)
    reply = department.in_the_list()
    assert department.stored(reply['workspace'])[0]['P'] == ('trainee', 'S', True)
    candidate = None if stage == 'unsent' else send(rota, department.publication, reply)['workspace']
    if stage == 'approved':
        candidate = rota.lifecycle(candidate, 'approve', 'approver')['workspace']
    older.__exit__(None, None, None)
    if stage == 'unsent':
        error = send(rota, department.publication, reply, status=409)['error']
    else:
        action, role = ('approve', 'approver') if stage == 'submitted' else ('publish', 'coordinator')
        error = rota.lifecycle(candidate, action, role, status=409)['error']
    assert error['code'] == 'ROLE_OF_ANOTHER_PERSON' and 'The change on 6 October' in error['message']
    pending = rota.get('coordinator', f'/api/publications/{department.publication}/pending-changes')
    if stage != 'unsent':
        pending = rota.command('coordinator', 'publication.changes.withdraw', {'reason': 'Make it again'},
                               target=department.publication, revision=pending['workspace']['revision'])
    pending = undo(rota, department.publication, reply, pending)
    again = department.in_the_list(revision=pending['workspace']['revision'])
    assert department.stored(send(rota, department.publication, again)['workspace']) == [
        {'P': STAFF, 'S': SUPERVISOR}, {'T': STAFF, 'S': STAFF}]


@pytest.mark.parametrize('stage', ['prepared', 'submitted', 'approved'])
def test_a_swap_from_before_the_update_does_not_go_out_with_the_role_of_another(rota, monkeypatch, stage):  # noqa: F811
    department = Department(rota, 'ordinary').publish()
    older = older_version(monkeypatch)
    candidate = department.between_colleagues()['workspace']
    for action, role in {'prepared': [], 'submitted': [('submit', 'coordinator')],
                         'approved': [('submit', 'coordinator'), ('approve', 'approver')]}[stage]:
        candidate = rota.lifecycle(candidate, action, role)['workspace']
    older.__exit__(None, None, None)
    action, role = {'prepared': ('submit', 'coordinator'), 'submitted': ('approve', 'approver'), 'approved': ('publish', 'coordinator')}[stage]
    error = rota.lifecycle(candidate, action, role, status=409)['error']
    assert error['code'] == 'SWAP_CONTENT_CHANGED' and 'Decline the swap in Requests' in error['message']
