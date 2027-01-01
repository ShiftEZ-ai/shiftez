"""Move with a named supervisor saves exactly that link on the moved seat, or nothing; ordinary Move and exchange keep
their behaviour. Synthetic people and duties only.

Supervisor options (access at the target, and the decision for a proposal) belong to `supervisor_options`. The
first tests stand in for its two functions to prove what Move does with them: it asks about the exact proposal it
saves, asks before any verdict or write, accepts only a complete yes for exactly the named person and still runs
every whole-rota check. The last ones run Move against the real options: dated trainee ranks, destination-day
authority, former links and real refusals."""
import hashlib
import json
import sys
from datetime import date
from types import ModuleType, SimpleNamespace
import uuid

import pytest
from sqlalchemy import func, select

from apps.api import models as m
from apps.api.auth import authenticate
from apps.api.db import transaction
from apps.api.errors import Problem, require
from apps.api.services import planning
from apps.api.snapshots import workspace_content
from .legacy_lead import historical_type

DAY = ('2026-10-04T08:00:00+02:00', '2026-10-04T12:00:00+02:00')
NEXT = ('2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00')
REASON = 'Move the trainee to the session with an open place'
POSTGRES = pytest.param('postgresql', marks=pytest.mark.postgres)
BOTH = pytest.mark.parametrize('h', ['sqlite', POSTGRES], indirect=True)
OPTIONS = 'apps.api.services.supervisor_options'


def at(times, person_id, **fields):
    return {'person_id': person_id, 'start': times[0], 'end': times[1], **fields}


def colleague(h, name, category=None):
    """A synthetic local member (of `category`, else the practitioners' rank) eligible for the clinic."""
    with transaction(h.app.state.engine, write=True) as db:
        department = db.get(m.Department, h.seed['department_id'])
        person = m.Person(organisation_id=department.organisation_id, display_name=name)
        db.add(person)
        db.flush()
        db.add(m.Membership(person_id=person.id, category_id=category or h.seed['category'], department_id=department.id,
                            starts_on=date(2020, 1, 1)))
        db.add(m.Eligibility(person_id=person.id, service_id=h.seed['services'][0], department_id=department.id,
                             starts_on=date(2020, 1, 1)))
        return person.id


def rank(h, person_id):
    h.command('coordinator', 'membership.create', {'person_id': person_id, 'category_id': h.seed['trainee_category'],
                                                   'starts_on': '2020-01-01'})


def moving(h, *, supervised=True, others_with='first', attached=False, source_lead=False, pairing=True):
    """A trainee on an earlier session, named to the first of two supervisors, and a target session with an open
    place where both supervisors are and another trainee is named to `others_with` (one trainee each).

    `supervised=False`: the target duty has no supervision. `pairing=False`: no trainee has to have a named supervisor. `attached`: a required attachment to the second
    supervisor. `source_lead`: the trainee is the only lead of a lead duty at the source."""
    trainee, first, second = h.seed['people']
    other = colleague(h, 'Synthetic second trainee', h.seed['trainee_category'])
    rank(h, trainee)
    if attached:
        h.configure('mentorships', {'person_id': trainee, 'mentor_id': second, 'starts_on': '2026-10-01',
                                    'ends_on': '2026-11-01', 'strength': 'required'}, role='coordinator')
    requirements = [{'minimum': 6}]
    typ = h.configure('assignment_types', {'name': 'Synthetic supervised move', 'starts_on': '2020-01-01',
        'definition': {'requirements': requirements, 'supervision': {
            'trainee_category_ids': [h.seed['trainee_category']], 'capability_id': h.seed['supervisor_capability'],
            'trainees_per_supervisor': 1, 'require_pairing': pairing}}})['record']['id']
    plain = None if supervised else h.configure('assignment_types', {'name': 'Synthetic unsupervised move',
        'starts_on': '2020-01-01', 'definition': {'requirements': requirements}})['record']['id']
    led = historical_type(h, {'name': 'Synthetic led session', 'starts_on': '2020-01-01', 'definition': {
        'requirements': requirements, 'lead': {'minimum': 1}}})['id'] if source_lead else None
    w = h.refresh_draft_baseline(h.workspace())
    seat = ({'participation': 'staff', 'team_lead': True} if source_lead
            else {'participation': 'trainee', 'supervisor_person_id': first})
    w = h.shift(w, *DAY, typ=led or typ, people=[at(DAY, first, participation='supervisor'),
                                                 at(DAY, trainee, **seat)])['workspace']
    team = [at(NEXT, first, participation='supervisor'), at(NEXT, second, participation='supervisor')]
    if supervised:
        team.append(at(NEXT, other, participation='trainee',
                       supervisor_person_id={'first': first, 'second': second}[others_with]))
    w = h.shift(w, *NEXT, typ=plain or typ, people=team)['workspace']
    rows = {row['start'][:10]: row for row in h.detail(w)['shifts']}
    source, target = rows['2026-10-04'], rows['2026-10-05']
    held = next(p for p in source['participants'] if p['person_id'] == trainee)
    return SimpleNamespace(w=w, source=source, target=target, seat=held, trainee=trainee, first=first, second=second,
                           other=other)


def outsider(h):
    """A person of the organisation with no record in this department, seated directly on a session."""
    with transaction(h.app.state.engine, write=True) as db:
        person = m.Person(organisation_id=h.seed['organisation_id'], display_name='Synthetic outside colleague')
        db.add(person)
        db.flush()
        return person.id


def add_seat(h, shift_id, person_id, **fields):
    with transaction(h.app.state.engine, write=True) as db:
        shift = db.get(m.Shift, shift_id)
        db.add(m.Assignment(shift_id=shift_id, person_id=person_id, start=shift.start, end=shift.end, **fields))


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


class Options:
    """Stands in for `supervisor_options`: who may be named at a target, and the decision for a proposal.

    `usable`: the people `require_destination_access` lets the actor name (others are refused as not found, alike
    whether they exist). `decide(call)`: the decision `supervisor_choices` returns. Every call is recorded with a
    digest of what it was given, in order."""

    def __init__(self, monkeypatch, usable=(), decide=None):
        self.usable, self.decide, self.calls = set(usable), decide, []
        from apps.api.services import supervisor_options
        # The real module with only these two functions replaced: final pairings keep the real authority checks.
        module = ModuleType(OPTIONS)
        module.__dict__.update({key: value for key, value in vars(supervisor_options).items() if not key.startswith('__')})
        module.require_destination_access = self.access
        module.supervisor_choices = self.choices
        monkeypatch.setitem(sys.modules, OPTIONS, module)

    def access(self, db, actor, person_id, shift):
        self.calls.append(('access', person_id, shift['id'], digest(shift)))
        require(person_id in self.usable, 'NOT_FOUND', 'Person not found', 404)

    def choices(self, db, actor, workspace, proposed, *, shift_id, trainee_person_id):
        self.calls.append(('decision', trainee_person_id, shift_id, digest(proposed)))
        return self.decide(SimpleNamespace(proposed=proposed, shift_id=shift_id, trainee_person_id=trainee_person_id,
                                           revision=workspace.revision))

    def kinds(self):
        return [call[0] for call in self.calls]


def access_before_each_decision(calls, access, decision):
    """Access is asked first and right before every decision (a preparation pass may stop after access)."""
    return bool(calls) and calls[0] == access and decision in calls and all(
        calls[i - 1] == access for i, call in enumerate(calls) if call == decision)


def yes(*eligible):
    return lambda call: {'is_trainee': True, 'eligible_ids': list(eligible)}


def actor_for(h, db, role='coordinator'):
    client = h.client(role)
    return authenticate(db, client.cookies['rota_session'], client.cookies['rota_csrf'], write=False)


def move(w, seat, target, supervisor=None):
    payload = {'workspace_id': w['id'], 'assignment_id': seat['id'], 'target_shift_id': target['id'], 'reason': REASON}
    if supervisor is not None:
        payload['supervisor_person_id'] = supervisor
    return {'kind': 'draft.move', 'expected_revision': w['revision'], 'payload': payload}


def preview(h, value, role='coordinator'):
    return h.client(role).post('/api/planner/preview', json=value)


def post(h, value, *, status=200, role='coordinator', key=None):
    reply = h.client(role).post('/api/commands', headers={'idempotency-key': key or str(uuid.uuid4())}, json=value)
    assert reply.status_code == status, reply.text
    return reply.json()


def state(h, w):
    """Every seat of the draft with its link, the evidence counts and the rota revision."""
    with transaction(h.app.state.engine) as db:
        seats = sorted((row.id, row.shift_id, row.person_id, row.supervisor_person_id, row.participation)
                       for row in db.scalars(select(m.Assignment).join(m.Shift).where(m.Shift.workspace_id == w['id'])))
        counts = tuple(db.scalar(select(func.count()).select_from(model))
                       for model in (m.ChangeSet, m.AuditEvent, m.CommandReceipt))
        return seats, counts, db.get(m.Workspace, w['id']).revision


def others(seats, *moved):
    ids = {seat['id'] for seat in moved}
    return [row for row in seats if row[0] not in ids]


@BOTH
@pytest.mark.parametrize('named', [False, True])
def test_the_proposal_is_the_after_state_and_writes_nothing(h, monkeypatch, named):
    f = moving(h, attached=True)
    options = Options(monkeypatch, usable={f.second})
    before = state(h, f.w)
    with transaction(h.app.state.engine, write=True) as db:
        actor, workspace = actor_for(h, db), db.get(m.Workspace, f.w['id'])
        current = workspace_content(db, workspace)
        was, proposed = planning.propose_move(db, actor, workspace, assignment_id=f.seat['id'], target_shift_id=f.target['id'],
                                              supervisor_person_id=f.second if named else None)
        assert not (db.new or db.dirty or db.deleted), 'A proposal writes nothing'
    assert was == current and state(h, f.w) == before
    shifts = {row['id']: row for row in proposed['shifts']}
    assert f.seat['id'] not in {p['id'] for p in shifts[f.source['id']]['participants']}
    seat, = [p for p in shifts[f.target['id']]['participants'] if p['id'] == f.seat['id']]
    target = shifts[f.target['id']]
    assert (seat['person_id'], seat['start'], seat['end'], seat['segments'], seat['supervisor_person_id']) == (
        f.trainee, target['start'], target['end'], [], f.second if named else None), 'Nothing is named automatically'
    # Only the moved seat differs: the same seat leaves its source and joins the target.
    unmoved = lambda content: [dict(row, participants=[p for p in row['participants'] if p['id'] != f.seat['id']])
                               for row in content['shifts']]
    assert unmoved(proposed) == unmoved(was) and proposed['workspace'] == was['workspace']
    # The named person's access is asked first, at the proposed target as it would be saved.
    assert options.calls == ([('access', f.second, f.target['id'], digest(target))] if named else [])


@BOTH
@pytest.mark.parametrize('case', ['source locked', 'target locked', 'same session', 'hidden', 'unknown',
                                  'not on the target', 'the trainee themself'])
def test_the_proposal_refuses_before_any_verdict(h, monkeypatch, case):
    f = moving(h)
    hidden = outsider(h)
    add_seat(h, f.target['id'], hidden, participation='supervisor')
    gone = colleague(h, 'Synthetic absent supervisor')
    options = Options(monkeypatch, usable={f.second, f.trainee, gone})
    named = {'hidden': hidden, 'unknown': str(uuid.uuid4()), 'not on the target': gone,
             'the trainee themself': f.trainee}.get(case, f.second)
    if case.endswith('locked'):
        with transaction(h.app.state.engine, write=True) as db:
            db.get(m.Shift, (f.source if case.startswith('source') else f.target)['id']).locked = True
    code = {'source locked': 'ASSIGNMENT_LOCKED', 'target locked': 'ASSIGNMENT_LOCKED', 'same session': 'INVALID_MOVE',
            'hidden': 'NOT_FOUND', 'unknown': 'NOT_FOUND'}.get(case, 'MOVE_INVALID')
    before = state(h, f.w)
    with transaction(h.app.state.engine, write=True) as db:
        actor, workspace = actor_for(h, db), db.get(m.Workspace, f.w['id'])
        with pytest.raises(Problem) as refused:
            planning.propose_move(db, actor, workspace, assignment_id=f.seat['id'],
                                  target_shift_id=(f.source if case == 'same session' else f.target)['id'],
                                  supervisor_person_id=named)
    assert refused.value.code == code and state(h, f.w) == before
    # Locks and sessions are refused before anyone is asked about; access is asked before the target is read.
    assert options.kinds() == ([] if code in {'ASSIGNMENT_LOCKED', 'INVALID_MOVE'} else ['access'])


@BOTH
def test_a_named_supervisor_is_previewed_then_saved_exactly_once_with_one_undo(h, monkeypatch):
    f = moving(h)
    options = Options(monkeypatch, usable={f.second}, decide=yes(f.second))
    value = move(f.w, f.seat, f.target, f.second)
    before, detail = state(h, f.w), h.detail(f.w)
    checked = preview(h, value)
    assert checked.status_code == 200, checked.text
    assert state(h, f.w) == before and h.detail(f.w)['shifts'] == detail['shifts'], 'A preview writes nothing'
    previewed = list(options.calls)
    # One save: the previewed payload, its source fingerprint and the original revision.
    value = {**value, 'expected_fingerprint': checked.json()['source_fingerprint']}
    key = str(uuid.uuid4())
    saved = post(h, value, key=key)
    current = {row['id']: row for row in h.detail(f.w)['shifts']}
    moved, = [p for p in current[f.target['id']]['participants'] if p['id'] == f.seat['id']]
    # Nobody chose the role, so none is stored: it is the one by rank and skill.
    assert (moved['person_id'], moved['role_on_duty'], moved['supervisor_person_id']) == (f.trainee, 'trainee', f.second)
    assert moved['participation'] == 'staff'
    assert (moved['start'], moved['end'], moved['segments']) == (current[f.target['id']]['start'],
                                                                 current[f.target['id']]['end'], [])
    assert f.seat['id'] not in {p['id'] for p in current[f.source['id']]['participants']}
    after = state(h, f.w)
    assert others(after[0], f.seat) == others(before[0], f.seat), 'No other link was named or renamed'
    assert after[1] == tuple(count + 1 for count in before[1]) and after[2] == before[2] + 1
    # Preview and save asked about the same person and the same after-state, access first, every time.
    asked = options.calls[len(previewed):]
    assert previewed and asked and {call[1:] for call in asked} == {call[1:] for call in previewed}
    assert access_before_each_decision(options.kinds(), 'access', 'decision'), options.kinds()
    calls = len(options.calls)
    assert post(h, value, key=key) == saved and state(h, f.w) == after, 'A retry replays its receipt'
    assert len(options.calls) == calls, 'and asks nothing again'
    h.command('coordinator', 'workspace.undo', {'reason': 'Restore the trainee and their supervisor'},
              f.w['id'], saved['workspace']['revision'])
    assert state(h, f.w)[0] == before[0]
    assert {row['id']: row['participants'] for row in h.detail(f.w)['shifts']} == {
        row['id']: row['participants'] for row in detail['shifts']}


FAULTS = {
    'absent': lambda f: lambda call: None,
    'empty': lambda f: lambda call: {},
    'eligible list missing': lambda f: lambda call: {'is_trainee': True},
    'trainee status unknown': lambda f: lambda call: {'is_trainee': None, 'eligible_ids': [f.second]},
    'not a trainee there': lambda f: lambda call: {'is_trainee': False, 'eligible_ids': [f.second]},
    'eligible ids not a list': lambda f: lambda call: {'is_trainee': True, 'eligible_ids': f.second},
    'another supervisor only': lambda f: yes(f.first),
    'no one eligible': lambda f: yes(),
}


@BOTH
@pytest.mark.parametrize('fault', sorted(FAULTS))
def test_anything_but_a_complete_yes_for_the_named_person_refuses_without_a_fallback(h, monkeypatch, fault):
    f = moving(h)
    options = Options(monkeypatch, usable={f.second}, decide=FAULTS[fault](f))
    value = move(f.w, f.seat, f.target, f.second)
    before = state(h, f.w)
    checked = preview(h, value)
    assert (checked.status_code, checked.json()['error']['code']) == (422, 'MOVE_INVALID'), checked.text
    assert post(h, value, status=422)['error']['code'] == 'MOVE_INVALID'
    assert state(h, f.w) == before, 'No other supervisor stands in and nothing is written'
    assert 'decision' in options.kinds()


@BOTH
@pytest.mark.parametrize('case', ['already supervising another trainee', 'source loses its only lead'])
def test_a_yes_still_meets_every_whole_rota_check(h, monkeypatch, case):
    lead = case == 'source loses its only lead'
    f = moving(h, source_lead=lead)
    named = f.second if lead else f.first
    Options(monkeypatch, usable={named}, decide=yes(named))
    before = state(h, f.w)
    refused = post(h, move(f.w, f.seat, f.target, named), status=422)
    assert refused['error']['code'] == 'MOVE_INVALID', refused
    found = {(row['code'], row.get('shift_id')) for row in refused['error']['details']['findings']}
    assert (('LEAD_GAP', f.source['id']) if lead else ('SUPERVISOR_CAPACITY', f.target['id'])) in found, refused
    assert state(h, f.w) == before


@BOTH
@pytest.mark.parametrize('case', ['former supervisor no longer usable', 'access lost after preview',
                                  'former supervisor still usable'])
def test_access_is_decided_afresh_for_each_request(h, monkeypatch, case):
    f = moving(h, others_with='second')
    # The seat's saved link is to the first supervisor: no history lets them be named again without access now.
    options = Options(monkeypatch, usable=set() if case == 'former supervisor no longer usable' else {f.first},
                      decide=yes(f.first))
    value = move(f.w, f.seat, f.target, f.first)
    before = state(h, f.w)
    if case == 'access lost after preview':
        assert preview(h, value).status_code == 200
        options.usable.clear()
    if case == 'former supervisor still usable':
        post(h, value)
        moved, = [row for row in state(h, f.w)[0] if row[0] == f.seat['id']]
        assert moved[1:4] == (f.target['id'], f.trainee, f.first)
        return
    asked = len(options.calls)
    refused = post(h, value, status=404)
    assert refused['error']['code'] == 'NOT_FOUND' and state(h, f.w) == before
    assert options.kinds()[asked:] and set(options.kinds()[asked:]) == {'access'}, 'Refused before any decision'


@BOTH
def test_a_hidden_supervisor_and_an_unknown_id_are_refused_alike(h, monkeypatch):
    f = moving(h)
    hidden = outsider(h)
    add_seat(h, f.target['id'], hidden, participation='supervisor')
    Options(monkeypatch, decide=yes(hidden))
    before = state(h, f.w)
    replies = [post(h, move(f.w, f.seat, f.target, named), status=404) for named in (hidden, str(uuid.uuid4()))]
    assert replies[0]['error'] == replies[1]['error'], 'Nothing tells a hidden person on the target from no one'
    assert state(h, f.w) == before


@BOTH
@pytest.mark.parametrize('case', ['attached supervisor named', 'unconfigured target clears the link'])
def test_an_ordinary_move_clears_the_link_and_keeps_automatic_naming(h, monkeypatch, case):
    attached = case == 'attached supervisor named'
    f = moving(h, **({'attached': True} if attached else {'supervised': False}))
    if not attached:
        # A trainee may not join a duty without supervision (SUPERVISION_UNCONFIGURED), so an unranked Staff seat
        # carries a legacy link instead.
        with transaction(h.app.state.engine, write=True) as db:
            for row in db.scalars(select(m.Membership).where(m.Membership.person_id == f.trainee,
                                                             m.Membership.category_id == h.seed['trainee_category'])):
                db.delete(row)
            db.get(m.Assignment, f.seat['id']).participation = 'staff'
    options = Options(monkeypatch)
    before = state(h, f.w)
    post(h, move(f.w, f.seat, f.target))
    after = state(h, f.w)
    moved, = [row for row in after[0] if row[0] == f.seat['id']]
    assert moved[1:4] == (f.target['id'], f.trainee, f.second if attached else None)
    assert others(after[0], f.seat) == others(before[0], f.seat)
    assert options.calls == [], 'An ordinary Move asks nothing about supervisors'


@BOTH
def test_an_exchange_takes_no_single_named_supervisor(h):
    f = moving(h)
    before = state(h, f.w)
    post(h, {'kind': 'draft.swap', 'expected_revision': f.w['revision'], 'payload': {
        'workspace_id': f.w['id'], 'first_assignment_id': f.seat['id'], 'supervisor_person_id': f.second,
        'second_assignment_id': next(p['id'] for p in f.target['participants'] if p['person_id'] == f.other),
        'reason': 'Exchange the two trainees'}}, status=422)
    assert state(h, f.w) == before, 'Only Move takes one; an exchange names one for each person who comes'


# Against the real supervisor options.

def asked(monkeypatch):
    """The real supervisor options, recorded in the order Move calls them; their verdicts are untouched."""
    from apps.api.services import supervisor_options
    calls = []
    for name in ('require_destination_access', 'supervisor_choices'):
        def recorded(*args, _name=name, _real=getattr(supervisor_options, name), **kwargs):
            calls.append(_name)
            return _real(*args, **kwargs)
        monkeypatch.setattr(supervisor_options, name, recorded)
    return calls


def local_membership(h, person, **dates):
    """Move every local membership of `person` to the given dates."""
    with transaction(h.app.state.engine, write=True) as db:
        for row in db.scalars(select(m.Membership).where(m.Membership.person_id == person,
                                                         m.Membership.department_id == h.seed['department_id'])):
            for key, value in dates.items():
                setattr(row, key, value)


@BOTH
def test_a_staff_seat_moves_into_a_training_place_with_exactly_the_named_supervisor(h, monkeypatch):
    """Design's keyboard case without the browser: Staff by participation and a trainee only by dated rank on the
    target, where exactly one supervisor is eligible."""
    from .test_manual_supervision_staffing import world
    w, _, target, trainee, supervisor, _ = world(h)
    created = h.shift(w, *NEXT, people=[trainee])
    w = h.lifecycle(created['workspace'], 'validate')['workspace']
    before = h.detail(w)
    source = next(row for row in before['shifts'] if row['id'] == created['shift_id'])
    seat, = source['participants']
    assert seat.get('participation', 'staff') == 'staff'
    calls = asked(monkeypatch)
    value = move(w, seat, target, supervisor)
    stored = state(h, w)
    checked = preview(h, value)
    assert checked.status_code == 200, checked.text
    assert state(h, w) == stored and h.detail(w)['shifts'] == before['shifts'], 'A preview writes nothing'
    value = {**value, 'expected_fingerprint': checked.json()['source_fingerprint']}
    key = str(uuid.uuid4())
    saved = post(h, value, key=key)
    rows = {row['id']: row for row in h.detail(w)['shifts']}
    assert not rows[source['id']]['participants']
    moved, = [p for p in rows[target['id']]['participants'] if p['person_id'] == trainee]
    # On the target they are what their rank says there, a trainee, with exactly the supervisor who was named.
    assert (moved['id'], moved['role_on_duty'], moved['supervisor_person_id']) == (seat['id'], 'trainee', supervisor)
    assert access_before_each_decision(calls, 'require_destination_access', 'supervisor_choices'), calls
    after, count = state(h, w), len(calls)
    assert after[1] == tuple(n + 1 for n in stored[1])
    assert post(h, value, key=key) == saved and state(h, w) == after and len(calls) == count
    h.command('coordinator', 'workspace.undo', {'reason': 'Restore the trainee to their earlier session'},
              w['id'], saved['workspace']['revision'])
    assert {row['id']: row['participants'] for row in h.detail(w)['shifts']} == {
        row['id']: row['participants'] for row in before['shifts']}


@BOTH
@pytest.mark.parametrize('case', ['local link ended before the target day', 'local link starts after it',
                                  'access lost after preview', 'authorised control', 'former supervisor still local',
                                  'former supervisor no longer local'])
def test_destination_day_authority_decides_before_any_eligibility(h, monkeypatch, case):
    former = case.startswith('former')
    f = moving(h, others_with='second' if former else 'first')
    named = f.first if former else f.second
    value = move(f.w, f.seat, f.target, named)
    calls = asked(monkeypatch)
    before = state(h, f.w)
    if case == 'access lost after preview':
        assert preview(h, value).status_code == 200
    if case in {'local link ended before the target day', 'access lost after preview',
                'former supervisor no longer local'}:
        local_membership(h, named, ends_on=date(2026, 10, 5))
    elif case == 'local link starts after it':
        local_membership(h, named, starts_on=date(2026, 10, 6))
    if case in {'authorised control', 'former supervisor still local'}:
        post(h, value)
        moved, = [row for row in state(h, f.w)[0] if row[0] == f.seat['id']]
        assert moved[1:4] == (f.target['id'], f.trainee, named)
        return
    del calls[:]
    refused = post(h, value, status=404)
    assert (refused['error']['code'], refused['error']['message']) == ('NOT_FOUND', 'Person not found'), refused
    assert state(h, f.w) == before
    assert calls and set(calls) == {'require_destination_access'}, 'No eligibility verdict without access'


@BOTH
@pytest.mark.parametrize('case', ['at capacity, another free', 'no eligible supervisor', 'ordinary staff seat',
                                  'duty without supervision'])
def test_the_real_decision_refuses_the_named_person_without_substitution(h, monkeypatch, case):
    f = moving(h, **({'supervised': False} if case == 'duty without supervision' else {}))
    with transaction(h.app.state.engine, write=True) as db:
        if case == 'no eligible supervisor':
            db.delete(db.scalar(select(m.Assignment).where(m.Assignment.shift_id == f.target['id'],
                                                           m.Assignment.person_id == f.second)))
        elif case == 'ordinary staff seat':
            for row in db.scalars(select(m.Membership).where(m.Membership.person_id == f.trainee,
                                                             m.Membership.category_id == h.seed['trainee_category'])):
                db.delete(row)
            seat = db.get(m.Assignment, f.seat['id'])
            seat.participation, seat.supervisor_person_id = 'staff', None
    named = f.second if case in {'ordinary staff seat', 'duty without supervision'} else f.first
    calls = asked(monkeypatch)
    before = state(h, f.w)
    value = move(f.w, f.seat, f.target, named)
    checked = preview(h, value)
    assert (checked.status_code, checked.json()['error']['code']) == (422, 'MOVE_INVALID'), checked.text
    assert post(h, value, status=422)['error']['code'] == 'MOVE_INVALID'
    assert state(h, f.w) == before, 'No other supervisor stands in and nothing is written'
    assert 'supervisor_choices' in calls
    if case == 'at capacity, another free':
        assert preview(h, move(f.w, f.seat, f.target, f.second)).status_code == 200
        assert state(h, f.w) == before


@BOTH
def test_real_options_refuse_a_hidden_person_like_no_one_and_leave_ordinary_moves_alone(h, monkeypatch):
    f = moving(h, attached=True)
    hidden = outsider(h)
    add_seat(h, f.target['id'], hidden, participation='supervisor')
    calls = asked(monkeypatch)
    before = state(h, f.w)
    replies = [post(h, move(f.w, f.seat, f.target, named), status=404) for named in (hidden, str(uuid.uuid4()))]
    assert replies[0]['error'] == replies[1]['error'] and state(h, f.w) == before
    del calls[:]
    post(h, move(f.w, f.seat, f.target))
    moved, = [row for row in state(h, f.w)[0] if row[0] == f.seat['id']]
    assert moved[1:4] == (f.target['id'], f.trainee, f.second) and calls == []


# Final pairings that a command makes, carries or redirects need authority on their own local day.

def shared_supervisor(h, *, namesake=False, sharing=True):
    """A colleague from another department, optionally with a namesake there, while sharing is `sharing`."""
    from .test_people_picker import other_department_people
    names = ['Synthetic shared supervisor'] * (2 if namesake else 1)
    with transaction(h.app.state.engine, write=True) as db:
        _, shared, *_ = other_department_people(db, h.seed['organisation_id'], *names)
        db.get(m.Organisation, h.seed['organisation_id']).share_people_between_departments = sharing
        return shared


def sharing(h, on):
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).share_people_between_departments = on


def link(h, seat_id, supervisor):
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Assignment, seat_id).supervisor_person_id = supervisor


def target_seat(h, f, person):
    with transaction(h.app.state.engine) as db:
        return db.scalar(select(m.Assignment.id).where(m.Assignment.shift_id == f.target['id'],
                                                       m.Assignment.person_id == person))


def exchange(f, theirs, **supervisors):
    return {'kind': 'draft.swap', 'expected_revision': f.w['revision'], 'payload': {
        'workspace_id': f.w['id'], 'first_assignment_id': f.seat['id'], 'second_assignment_id': theirs,
        'reason': 'Exchange the two trainees', **supervisors}}


@BOTH
@pytest.mark.parametrize('case', ['two may', 'expired by the target day', 'expired, two others may'])
def test_an_exchange_names_only_a_supervisor_who_may_be_named_that_day(h, case):
    """No link stays on a seat for the next person. The one supervisor there whom the planner may name on that local day is
    named, without a question; of several one is chosen first. Somebody the planner may not name is neither named nor listed,
    and choosing them is refused as for an unknown person."""
    f = moving(h)
    theirs, able = target_seat(h, f, f.other), {f.first, f.second}
    if case != 'two may':
        local_membership(h, f.first, ends_on=date(2026, 10, 5))
        able = {f.second}
    if case == 'expired, two others may':
        third = colleague(h, 'Synthetic third supervisor')
        with transaction(h.app.state.engine, write=True) as db:
            for skill in ('capability', 'supervisor_capability'):
                db.add(m.CapabilityGrant(person_id=third, capability_id=h.seed[skill], department_id=h.seed['department_id'],
                                         granted_by=h.seed['identities']['credentialer'], evidence='Synthetic qualification',
                                         starts_on=date(2020, 1, 1)))
        add_seat(h, f.target['id'], third, participation='supervisor')
        able.add(third)
    before, taken = state(h, f.w), f.second
    if case != 'two may':
        wrong = [post(h, exchange(f, theirs, supervisors={f.trainee: named}), status=422) for named in (f.first, str(uuid.uuid4()))]
        assert wrong[0]['error'] == wrong[1]['error'] and wrong[0]['error']['code'] == 'SUPERVISOR_SELECTION_INVALID'
        assert state(h, f.w) == before
    if len(able) > 1:
        asked = post(h, exchange(f, theirs), status=409)['error']
        [question] = asked['details']['choices']
        assert (asked['code'], question['person_id'], set(question['supervisor_person_ids'])) == ('SUPERVISOR_CHOICE_REQUIRED', f.trainee, able)
        assert state(h, f.w) == before, 'Nothing exchanged, revision and history unchanged'
        if case == 'two may':
            taken = f.first
        post(h, exchange(f, theirs, supervisors={f.trainee: taken}))
    else:
        post(h, exchange(f, theirs))
    seats = {row[0]: row[1:4] for row in state(h, f.w)[0]}
    assert seats[f.seat['id']] == (f.source['id'], f.other, f.first), 'the only supervisor of the source day, local then'
    assert seats[theirs] == (f.target['id'], f.trainee, taken)


@BOTH
def test_an_exchange_is_refused_where_nobody_may_be_named(h):
    """The only supervisor of the source day is local from the next day on: chosen or not, they are never named there. A draft
    takes no exchange that leaves a trainee unpaired, as it takes no such replacement or move."""
    f = moving(h)
    local_membership(h, f.first, starts_on=date(2026, 10, 5))
    theirs, before = target_seat(h, f, f.other), state(h, f.w)
    chosen = post(h, exchange(f, theirs, supervisors={f.trainee: f.second, f.other: f.first}), status=422)
    assert chosen['error']['code'] == 'SUPERVISOR_SELECTION_INVALID'
    refused = post(h, exchange(f, theirs, supervisors={f.trainee: f.second}), status=422)
    assert refused['error']['code'] == 'SWAP_INVALID'
    assert [(row['code'], row['person_id']) for row in refused['error']['details']['findings']] == [('SUPERVISION_PAIRING', f.other)]
    assert f.first not in json.dumps(refused), 'The refusal names no supervisor'
    assert state(h, f.w) == before, 'Neither side was saved'


@BOTH
def test_an_exchange_leaves_a_trainee_without_a_supervisor_where_none_is_demanded(h):
    """The same people on a duty whose rules ask for no named supervisor: saved, and still nobody is named who may not be."""
    f = moving(h, pairing=False)
    local_membership(h, f.first, starts_on=date(2026, 10, 5))
    theirs = target_seat(h, f, f.other)
    post(h, exchange(f, theirs, supervisors={f.trainee: f.second}))
    seats = {row[0]: row[1:4] for row in state(h, f.w)[0]}
    assert seats[f.seat['id']] == (f.source['id'], f.other, None) and seats[theirs] == (f.target['id'], f.trainee, f.second)


@BOTH
def test_an_exchange_hands_no_staying_trainee_to_somebody_who_may_not_be_named(h):
    """A supervisor's place is exchanged: the trainee who stays would follow it to a colleague who is no longer local."""
    f = moving(h, others_with='second')
    theirs = target_seat(h, f, f.second)
    mine = next(p['id'] for p in f.source['participants'] if p['person_id'] == f.first)
    with transaction(h.app.state.engine, write=True) as db:  # the first supervisor is on the source day only
        db.delete(db.get(m.Assignment, target_seat(h, f, f.first)))
    local_membership(h, f.first, ends_on=date(2026, 10, 5))
    before = state(h, f.w)
    value = {**exchange(f, theirs), 'payload': {**exchange(f, theirs)['payload'], 'first_assignment_id': mine}}
    refused = post(h, value, status=404)
    assert (refused['error']['code'], refused['error']['message']) == ('NOT_FOUND', 'Person not found'), refused
    assert state(h, f.w) == before


@BOTH
@pytest.mark.parametrize('case', ['expired by the target day', 'lost after preview', 'allowed control'])
def test_an_automatic_name_is_only_ever_someone_local_on_the_target_day(h, case):
    """Automatic naming chooses only supervisors who qualify on the target day, and a local link that ended does not
    qualify: the trainee is left unpaired and the whole Move is refused as invalid, naming nobody (measured in round
    12). The final pairing check behind it would refuse an unauthorised pairing as not found."""
    f = moving(h, attached=True)
    value = move(f.w, f.seat, f.target)
    before = state(h, f.w)
    if case == 'lost after preview':
        assert preview(h, value).status_code == 200
    if case != 'allowed control':
        local_membership(h, f.second, ends_on=date(2026, 10, 5))
        refused = post(h, value, status=422)
        assert refused['error']['code'] == 'MOVE_INVALID', refused
        assert ('SUPERVISION_PAIRING', f.trainee) in {(row['code'], row.get('person_id'))
                                                      for row in refused['error']['details']['findings']}, refused
        assert f.second not in json.dumps(refused), 'The refusal names no supervisor'
        assert state(h, f.w) == before
        return
    post(h, value)
    moved, = [row for row in state(h, f.w)[0] if row[0] == f.seat['id']]
    assert moved[1:4] == (f.target['id'], f.trainee, f.second)


@BOTH
@pytest.mark.parametrize('case', ['retained with a namesake', 'retained after sharing is revoked',
                                  'named afresh with a namesake'])
def test_a_retained_pairing_stands_on_current_membership_and_a_new_one_on_strict_authority(h, case):
    """The target's other trainee was already paired with a colleague shared from another department. That exact
    pairing stays while sharing is on, whatever namesakes exist; a new choice of that colleague needs an unambiguous
    match, and once sharing is revoked the kept pairing has no authority either."""
    f = moving(h, attached=True)
    shared = shared_supervisor(h, namesake=case != 'retained after sharing is revoked')
    add_seat(h, f.target['id'], shared, participation='supervisor')
    link(h, target_seat(h, f, f.other), shared)
    if case == 'retained after sharing is revoked':
        sharing(h, False)
    before = state(h, f.w)
    if case == 'retained with a namesake':
        post(h, move(f.w, f.seat, f.target))
        after = state(h, f.w)
        assert [row for row in after[0] if row[0] == target_seat(h, f, f.other)][0][3] == shared
        return
    if case == 'named afresh with a namesake':
        assert post(h, move(f.w, f.seat, f.target, shared), status=404)['error']['code'] == 'NOT_FOUND'
    else:
        refused = post(h, move(f.w, f.seat, f.target), status=409)['error']
        assert (refused['code'], refused['details']) == ('SUPERVISOR_UNAVAILABLE', {'seats': [
            {'assignment_id': target_seat(h, f, f.other), 'person_id': f.other}]}), refused
        assert shared not in json.dumps(refused), 'The lapsed supervisor is not named'
    assert state(h, f.w) == before


def copy_rota(h, w, status=200):
    return h.command('coordinator', 'workspace.create', {
        'name': 'Synthetic next week', 'starts_on': '2026-10-11', 'ends_on': '2026-10-18',
        'source_workspace_id': w['id'], 'source_revision': w['revision'], 'copy_people': True}, status=status)


def rota_count(h):
    with transaction(h.app.state.engine) as db:
        return db.scalar(select(func.count()).select_from(m.Workspace))


@BOTH
@pytest.mark.parametrize('case', ['expired by the new days', 'sharing revoked', 'allowed control',
                                  'carried link on a duty without supervision, expired',
                                  'carried link on a duty without supervision, still local'])
def test_copying_a_rota_with_its_people_needs_authority_for_every_carried_link(h, case):
    legacy = case.startswith('carried link on a duty without supervision')
    f = moving(h, supervised=not legacy)
    if legacy:
        # Only an unconfigured duty keeps a link. A copy carries it to new days, so it is checked like any other.
        link(h, f.seat['id'], None)
        link(h, target_seat(h, f, f.second), f.first)
        if case.endswith('expired'):
            local_membership(h, f.first, ends_on=date(2026, 10, 11))
    elif case == 'expired by the new days':
        local_membership(h, f.first, ends_on=date(2026, 10, 11))
    elif case == 'sharing revoked':
        shared = shared_supervisor(h)
        add_seat(h, f.target['id'], shared, participation='supervisor')
        link(h, target_seat(h, f, f.other), shared)
        sharing(h, False)
    w = h.detail(f.w)['workspace']
    rotas = rota_count(h)
    if case in {'expired by the new days', 'sharing revoked', 'carried link on a duty without supervision, expired'}:
        refused = copy_rota(h, w, status=404)
        assert refused['error']['code'] == 'NOT_FOUND' and rota_count(h) == rotas, 'No rota was created'
        return
    copied = copy_rota(h, w)['workspace']
    with transaction(h.app.state.engine) as db:
        links = sorted((row.person_id, row.supervisor_person_id) for row in db.scalars(
            select(m.Assignment).join(m.Shift).where(m.Shift.workspace_id == copied['id'])) if row.supervisor_person_id)
    assert links == ([(f.second, f.first)] if legacy else sorted([(f.trainee, f.first), (f.other, f.first)]))


@BOTH
@pytest.mark.parametrize('case', ['redo after access is lost', 'redo with a placement block too', 'redo control'])
def test_undo_restores_the_recorded_draft_and_redo_needs_authority_again(h, case):
    """Undo puts back exactly the recorded draft, under the usual checks and nothing more, even when the restored
    link's supervisor is no longer local. Redo places people forward again: the pairing it restores needs authority
    now, checked before a placement refusal could name anyone, and a refusal changes nothing."""
    f = moving(h)
    saved = post(h, move(f.w, f.seat, f.target, f.second))
    local_membership(h, f.first, starts_on=date(2026, 10, 5))  # the source link's supervisor is not local that day
    undone = h.command('coordinator', 'workspace.undo', {'reason': 'Put the trainee back'}, f.w['id'],
                       saved['workspace']['revision'])
    seat, = [row for row in state(h, f.w)[0] if row[0] == f.seat['id']]
    assert seat[1:4] == (f.source['id'], f.trainee, f.first), 'Undo restored the recorded pairing exactly'
    if case == 'redo with a placement block too':
        h.command('coordinator', 'availability.record', {'person_id': f.trainee, 'start': NEXT[0], 'end': NEXT[1],
                                                         'kind': 'recorded_leave', 'private_reason': 'Synthetic leave'})
    if case != 'redo control':
        local_membership(h, f.second, ends_on=date(2026, 10, 5))
    revision = h.detail(f.w)['workspace']['revision']
    before = state(h, f.w)
    value = {'kind': 'workspace.redo', 'target_id': f.w['id'], 'expected_revision': revision,
             'payload': {'reason': 'Move the trainee again'}}
    if case == 'redo control':
        post(h, value)
        seat, = [row for row in state(h, f.w)[0] if row[0] == f.seat['id']]
        assert seat[1:4] == (f.target['id'], f.trainee, f.second) and undone
        return
    refused = post(h, value, status=404)
    assert refused['error']['code'] == 'NOT_FOUND', 'Refused for authority before REDO_BLOCKED could name anyone'
    assert state(h, f.w) == before, 'Nothing redone; revision and history unchanged'


@BOTH
def test_an_unchanged_legacy_link_stays_through_move_undo_and_redo(h):
    """On a duty without supervision a link kept on the same session and day is not rechecked, even when its
    supervisor's local membership has ended: Move, Undo and Redo leave it as it is."""
    f = moving(h, supervised=False)
    with transaction(h.app.state.engine, write=True) as db:
        for row in db.scalars(select(m.Membership).where(m.Membership.person_id == f.trainee,
                                                         m.Membership.category_id == h.seed['trainee_category'])):
            db.delete(row)
        db.get(m.Assignment, f.seat['id']).participation = 'staff'
    legacy = target_seat(h, f, f.second)
    link(h, legacy, f.first)
    local_membership(h, f.first, ends_on=date(2026, 10, 5))
    saved = post(h, move(f.w, f.seat, f.target))
    undone = h.command('coordinator', 'workspace.undo', {'reason': 'Put the person back'}, f.w['id'],
                       saved['workspace']['revision'])['workspace']
    post(h, {'kind': 'workspace.redo', 'target_id': f.w['id'], 'expected_revision': undone['revision'],
             'payload': {'reason': 'Move the person again'}})
    seats = {row[0]: row[1:4] for row in state(h, f.w)[0]}
    assert seats[legacy] == (f.target['id'], f.second, f.first)
    assert seats[f.seat['id']] == (f.target['id'], f.trainee, None)


@BOTH
@pytest.mark.parametrize('case', ['hidden supervisor', 'kept plan after sharing is revoked'])
def test_issue_replace_preview_and_apply_refuse_a_supervisor_without_authority_alike(h, monkeypatch, case):
    """Through the API: a replacement plan that would name a supervisor the department may not name on that
    session's day is refused as not found by the preview and by Apply alike, and nothing is replaced. A plan kept
    from an earlier preview is checked afresh: revoking sharing after it refuses both."""
    from apps.api.services import issues as service
    from apps.api.services.issues import issue_key
    from .test_resolve_issues import issues as findings, leave_rota, preview as replacement_preview
    w = leave_rota(h)
    keys = [issue_key(f) for f in findings(h, w, 'UNAVAILABLE')]
    shown = replacement_preview(h, w, keys)
    named = outsider(h) if case == 'hidden supervisor' else shared_supervisor(h)
    planned = service.best_replacements

    def naming(*args, **kwargs):
        return [{**row, 'supervisor_person_id': named} if row.get('replacement_id') else row
                for row in planned(*args, **kwargs)]
    monkeypatch.setattr(service, 'best_replacements', naming)
    monkeypatch.setattr(service, 'PLANS', {})
    if case != 'hidden supervisor':
        kept = replacement_preview(h, w, keys)  # sharing on: an unambiguous shared match may be named
        assert any(row.get('supervisor_person_id') == named for row in kept['plan']) and len(service.PLANS) == 1
        sharing(h, False)
        shown = kept
    before = state(h, w)
    refused = [replacement_preview(h, w, keys, status=404), h.command(
        'coordinator', 'issues.resolve', {'workspace_id': w['id'], 'action': 'replace', 'keys': keys,
                                          'reason': 'Resolve issues', 'plan_hash': shown['plan_hash']},
        revision=w['revision'], status=404)]
    for reply in refused:
        assert reply['error'] == {'code': 'NOT_FOUND', 'message': 'Person not found', 'details': None}, reply
    assert state(h, w) == before


def held_trials(monkeypatch):
    """Hold each real supervisor trial (its first step, the people index) until released; record how many ran."""
    import threading
    from apps.api.services import supervisor_options
    entered, release, trials = threading.Event(), threading.Event(), []
    real = supervisor_options.people_index

    def held(source):
        trials.append(1)
        entered.set()
        assert release.wait(120)
        return real(source)
    monkeypatch.setattr(supervisor_options, 'people_index', held)
    return entered, release, trials


@BOTH
@pytest.mark.parametrize('inputs', ['unchanged', 'changed while preparing'])
def test_a_named_move_runs_its_trial_off_the_writer_and_replays_only_the_same_inputs(h, monkeypatch, inputs):
    """The named Move's eligibility trial runs between its passes: an unrelated save commits while it is held. The
    writer reuses it only for the same inputs; changed inputs refuse as stale, with no second trial and no fallback."""
    import threading
    from .governance_support import identity
    f = moving(h)
    identity(h, 'move-bystander', ['coordinator'])
    other = h.command('move-bystander', 'workspace.create', {'name': 'Synthetic unrelated rota', 'starts_on':
        '2026-10-04', 'ends_on': '2026-10-11', 'base_publication_id': None}, hydrate_validation=False)['workspace']
    h.client('coordinator')  # sign-in is audited: before the baseline
    before = state(h, f.w)
    entered, release, trials = held_trials(monkeypatch)
    replies = {}
    value = move(f.w, f.seat, f.target, f.second)
    moving_thread = threading.Thread(target=lambda: replies.update(move=h.client('coordinator').post(
        '/api/commands', headers={'idempotency-key': str(uuid.uuid4())}, json=value)))
    moving_thread.start()
    try:
        assert entered.wait(120)  # the trial is running, held here between the passes
        unrelated = {'kind': 'shift.create', 'expected_revision': other['revision'], 'payload': {
            'workspace_id': other['id'], 'assignment_type_id': h.seed['type'], 'location_id': h.seed['locations'][0],
            'service_ids': [h.seed['services'][0]], 'start': DAY[0], 'end': DAY[1], 'attributes': {},
            'participants': [], 'override_reason': REASON}}
        saving = threading.Thread(target=lambda: replies.update(save=h.client('move-bystander').post(
            '/api/commands', headers={'idempotency-key': str(uuid.uuid4())}, json=unrelated)))
        saving.start()
        saving.join(120)
        assert not saving.is_alive() and replies['save'].status_code == 200, replies.get('save')
        if inputs != 'unchanged':
            with transaction(h.app.state.engine, write=True) as db:  # bound input, same rota revision
                db.get(m.Shift, f.target['id']).revision += 1
    finally:
        release.set()
        moving_thread.join(120)
    assert len(trials) == 1, 'One trial, prepared off the writer; the writer never runs another'
    if inputs == 'unchanged':
        assert replies['move'].status_code == 200, replies['move'].text
        moved, = [row for row in state(h, f.w)[0] if row[0] == f.seat['id']]
        assert moved[1:4] == (f.target['id'], f.trainee, f.second)
    else:
        assert replies['move'].status_code == 409 and replies['move'].json()['error']['code'] == 'STALE_INPUTS'
        assert state(h, f.w)[0] == before[0], 'Nothing moved and no other supervisor was named'


OVERNIGHT = ('2026-10-04T20:00:00+02:00', '2026-10-05T08:00:00+02:00')


def overnight_attachment(h, *, supervisor_from):
    """A trainee by dated rank only from day two of an overnight duty, attached (required) to a supervisor who is a
    local member from `supervisor_from`; a supervised duty with one trainee per supervisor."""
    trainee, _, second = h.seed['people']
    h.command('coordinator', 'membership.create', {'person_id': trainee, 'category_id': h.seed['trainee_category'],
                                                   'starts_on': '2026-10-05'})
    h.configure('mentorships', {'person_id': trainee, 'mentor_id': second, 'starts_on': '2026-10-01',
                                'ends_on': '2026-11-01', 'strength': 'required'}, role='coordinator')
    local_membership(h, second, starts_on=supervisor_from)
    typ = h.configure('assignment_types', {'name': 'Synthetic overnight supervised duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1}], 'supervision': {
            'trainee_category_ids': [h.seed['trainee_category']], 'capability_id': h.seed['supervisor_capability'],
            'trainees_per_supervisor': 1, 'require_pairing': True}}})['record']['id']
    payload = {'assignment_type_id': typ, 'location_id': h.seed['locations'][0],
               'service_ids': [h.seed['services'][0]], 'start': OVERNIGHT[0], 'end': OVERNIGHT[1], 'attributes': {},
               'participants': [at(OVERNIGHT, trainee), at(OVERNIGHT, second, participation='supervisor')]}
    return trainee, second, payload


def links(h, w):
    with transaction(h.app.state.engine) as db:
        return sorted((row.person_id, row.supervisor_person_id) for row in db.scalars(
            select(m.Assignment).join(m.Shift).where(m.Shift.workspace_id == w['id'])) if row.supervisor_person_id)


@BOTH
@pytest.mark.parametrize('path', ['preview', 'save', 'bulk'])
@pytest.mark.parametrize('supervisor_from', [date(2026, 10, 5), date(2020, 1, 1)], ids=['day two', 'control'])
def test_an_automatic_pair_needs_authority_on_the_local_start_day(h, path, supervisor_from):
    """An overnight trainee needs supervision only on day two, where the attached supervisor qualifies. Their local
    membership starts on day two, so the pair named automatically has no authority on the session's local start day:
    preview, save and bulk creation all refuse it as not found. A member from day one is named (control)."""
    trainee, second, payload = overnight_attachment(h, supervisor_from=supervisor_from)
    w = h.workspace()
    refused = supervisor_from > date(2026, 10, 4)
    value = {'kind': 'shift.create', 'expected_revision': w['revision'],
             'payload': {**payload, 'workspace_id': w['id'], 'override_reason': REASON}}
    if path == 'bulk':
        value = {'kind': 'bulk.apply', 'target_id': None, 'expected_revision': None, 'payload': {
            'reason': REASON, 'items': [{
            'item_kind': 'shift.create', 'target_id': w['id'], 'expected_revision': w['revision'],
            'payload': {**payload, 'workspace_id': w['id']}}]}}
    before = state(h, w)
    if path == 'preview':
        reply = preview(h, value)
        assert reply.status_code == (404 if refused else 200), reply.text
        if refused:
            assert reply.json()['error'] == {'code': 'NOT_FOUND', 'message': 'Person not found', 'details': None}
        assert state(h, w) == before, 'A preview writes nothing'
        return
    reply = post(h, value, status=404 if refused else 200)
    if refused:
        assert reply['error']['code'] == 'NOT_FOUND' and second not in json.dumps(reply)
        assert state(h, w) == before, 'Nothing saved and nobody named'
    else:
        assert links(h, w) == [(trainee, second)]


@BOTH
@pytest.mark.parametrize('case', ['sharing revoked before redo', 'redo control'])
def test_redo_checks_the_links_it_restores_on_a_cancelled_copy(h, case):
    """A cancelled session's links are restored by Redo too, and Reopen later makes them active without naming
    anyone: Redo checks them strictly on the copy's day, as the copy itself did."""
    f = moving(h, attached=True)
    shared = shared_supervisor(h)
    add_seat(h, f.target['id'], shared, participation='supervisor')
    link(h, target_seat(h, f, f.other), shared)
    w = h.detail(f.w)['workspace']
    w = h.command('coordinator', 'shift.action', {'workspace_id': w['id'], 'shift_ids': [f.target['id']],
                  'action': 'cancel', 'reason': 'Synthetic closed clinic'}, revision=w['revision'])['workspace']
    copied = h.command('coordinator', 'shift.copy', {'workspace_id': w['id'], 'shift_ids': [f.target['id']],
                       'offset_days': 1, 'reason': 'Synthetic repeat of the closed clinic'}, revision=w['revision'])
    assert (f.other, shared) in links(h, w) and links(h, w).count((f.other, shared)) == 2, 'The copy carried the link'
    undone = h.command('coordinator', 'workspace.undo', {'reason': 'Take the copy back'}, w['id'],
                       copied['workspace']['revision'])
    assert links(h, w).count((f.other, shared)) == 1, 'Undo restored the recorded draft exactly'
    if case != 'redo control':
        sharing(h, False)
    before = state(h, w)
    value = {'kind': 'workspace.redo', 'target_id': w['id'], 'expected_revision': undone['workspace']['revision'],
             'payload': {'reason': 'Copy the closed clinic again'}}
    if case == 'redo control':
        post(h, value)
        assert links(h, w).count((f.other, shared)) == 2
        return
    refused = post(h, value, status=404)
    assert refused['error'] == {'code': 'NOT_FOUND', 'message': 'Person not found', 'details': None}, refused
    assert state(h, w) == before, 'Nothing redone; revision and history unchanged'


@BOTH
@pytest.mark.parametrize('path', ['preview', 'save'])
def test_a_qualifying_kept_link_reaches_naming_and_an_unauthorised_automatic_pair_is_not_found(h, monkeypatch, path):
    """The overnight session keeps a qualifying link. An edit adds the day-two trainee and their attached supervisor,
    whose local membership starts on day two: the save gets past its checks of chosen and kept links, names that
    supervisor automatically, and the final check refuses the pair as not found. Nothing changes."""
    from .test_be_wave4_draft_actions import edit_command
    trainee, second, payload = overnight_attachment(h, supervisor_from=date(2026, 10, 5))
    first = h.seed['people'][1]
    kept = colleague(h, 'Synthetic kept trainee', h.seed['trainee_category'])
    w = h.workspace()
    created = h.command('coordinator', 'shift.create', {
        **payload, 'workspace_id': w['id'], 'override_reason': REASON, 'participants': [
            at(OVERNIGHT, first, participation='supervisor'),
            at(OVERNIGHT, kept, participation='trainee', supervisor_person_id=first)]}, revision=w['revision'])
    w = created['workspace']
    assert links(h, w) == [(kept, first)], 'The world starts valid with the qualifying link saved'
    shift = next(row for row in h.detail(w)['shifts'] if row['id'] == created['shift_id'])
    calls, real = [], planning.name_attached_supervisors

    def recorded(*args, **kwargs):
        named = real(*args, **kwargs)
        calls.append(named)
        return named
    monkeypatch.setattr(planning, 'name_attached_supervisors', recorded)
    edit = edit_command(w, shift, [*shift['participants'], at(OVERNIGHT, trainee),
                                   at(OVERNIGHT, second, participation='supervisor')])
    before = state(h, w)
    reply = preview(h, edit) if path == 'preview' else h.client('coordinator').post(
        '/api/commands', headers={'idempotency-key': str(uuid.uuid4())}, json=edit)
    assert reply.status_code == 404, reply.text
    assert reply.json()['error'] == {'code': 'NOT_FOUND', 'message': 'Person not found', 'details': None}
    assert second not in reply.text
    # Every naming attempt (one per preparation pass) named exactly that pair and no one else, then it was refused.
    assert calls and all(named == {(trainee, second)} for named in calls), calls
    assert state(h, w) == before and links(h, w) == [(kept, first)]
