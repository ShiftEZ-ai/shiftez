"""Add and Replace on a published duty: the new person has their own role there, by rank and skills, as Auto-schedule
decides it, and a supervisor only by name and only as a trainee."""
import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services.planning import domain_snapshot
from packages.domain.supervision_teams import shown_role
from packages.domain.time import aware
from packages.domain.validation import role_on_duty
from .test_added_person_starts_without_overtime import seat
from .test_reason_stays_with_its_person import FIRST, SECOND, change, errors, issued, rota, send, undo  # noqa: F401
from .unit_seed import fast_publish, fast_shift, fast_workspace


def booked(person_id, span, **fields):
    return {'person_id': person_id, 'start': span[0], 'end': span[1], **fields}


def supervised(h, *, first=True, new='colleague', per_supervisor=1):
    """A trainee and a supervisor on the first duty (or nobody); the new person is a trainee, a supervisor or neither."""
    typ = h.configure('assignment_types', {'name': 'Supervised duty', 'starts_on': '2020-01-01', 'definition': {
        'requirements': [{'minimum': 1}] if first else [], 'supervision': {'trainee_category_ids': [h.seed['trainee_category']],
            'capability_id': h.seed['supervisor_capability'], 'trainees_per_supervisor': per_supervisor,
            'require_pairing': False}}})['record']['id']
    person = h.seed['people'][2]
    if new == 'trainee':
        h.command('coordinator', 'membership.create', {'person_id': person, 'category_id': h.seed['trainee_category'],
                                                       'starts_on': '2020-01-01'})
    if new == 'colleague':
        with transaction(h.app.state.engine, write=True) as db:
            for grant in db.scalars(select(m.CapabilityGrant).where(m.CapabilityGrant.person_id == person,
                    m.CapabilityGrant.capability_id == h.seed['supervisor_capability'])):
                grant.revoked = True
            db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    trainee, supervisor = sorted(h.seed['people'][:2])  # a session lists its people by their id
    people = [booked(trainee, FIRST, participation='trainee'), booked(supervisor, FIRST)] if first else []
    w = fast_shift(h, fast_workspace(h), *FIRST, typ=typ, people=people)['workspace']
    # Their other duty of the month: as a trainee with a supervisor, or as staff.
    w = (fast_shift(h, w, *SECOND, typ=typ, people=[booked(person, SECOND, participation='trainee'), supervisor])
         if new == 'trainee' else fast_shift(h, w, *SECOND, people=[person]))['workspace']
    return issued(h, fast_publish(h, w)['publication_id'])


def own_places(h, workspace):
    """[{person: their place}] of each duty in order, with the role that the coordinator reads: the check counts the same one.
    Where nobody chose a role, "staff" is stored."""
    with transaction(h.app.state.engine) as db:
        data = domain_snapshot(db, db.get(m.Workspace, workspace['id']), include_fairness=False)
        counted = {p['id']: role_on_duty(data, duty, p) for duty in data['shifts'] for p in duty['participants']}
    duties = sorted(h.detail(workspace)['shifts'], key=lambda duty: aware(duty['start']))
    places = [{p['person_id']: {**p, 'participation': shown_role(p)} for p in duty['participants']} for duty in duties]
    for p in (p for duty in places for p in duty.values()):
        assert p['participation'] == counted[p['id']], 'people read the role that the check counts'
    return places


def own_place(h, workspace, person):
    """Their place on the first duty."""
    return own_places(h, workspace)[0][person]


def codes(reply):
    return {f['code'] for f in reply['validation']['findings'] if f['severity'] == 'error'}


@pytest.mark.parametrize('new, role', [('trainee', 'trainee'), ('colleague', 'staff'), ('supervisor', 'supervisor')])
@pytest.mark.parametrize('first', [True, False], ids=['beside a trainee', 'empty duty'])
def test_an_added_person_has_their_own_role(rota, first, new, role):  # noqa: F811
    h = rota
    publication_id, one, _ = supervised(h, first=first, new=new, per_supervisor=2)
    added = change(h, publication_id, one, 'add', person=2)
    assert own_place(h, added['workspace'], h.seed['people'][2])['participation'] == role
    assert added['change']['role'] == role, 'the coordinator reads it before sending'


@pytest.mark.parametrize('new, gap', [('trainee', True), ('colleague', False)])
def test_only_a_second_trainee_needs_more_supervision(rota, new, gap):  # noqa: F811
    """One supervisor may take one trainee."""
    h = rota
    publication_id, one, _ = supervised(h, new=new)
    assert ('SUPERVISION_GAP' in codes(change(h, publication_id, one, 'add', person=2))) is gap


@pytest.mark.parametrize('first', [True, False], ids=['beside a trainee', 'empty duty'])
def test_a_limit_that_counts_trainees_counts_the_added_one(rota, first):  # noqa: F811
    h = rota
    new = h.seed['people'][2]
    h.policy({'kind': 'block_quota', 'starts_on': '2026-10-01', 'ends_on': '2026-11-01', 'metric': 'duties',
              'comparison': 'maximum', 'amount': 1, 'participation': ['trainee']}, {'person_id': new})
    publication_id, one, _ = supervised(h, first=first, new='trainee', per_supervisor=2)
    added = change(h, publication_id, one, 'add', person=2)
    assert 'QUOTA_ABOVE_MAXIMUM' in errors(send(h, publication_id, added, status=422), new)


@pytest.mark.parametrize('new, counted', [('colleague', True), ('supervisor', False)])
def test_a_limit_for_staff_only_leaves_out_an_added_supervisor(rota, new, counted):  # noqa: F811
    """Somebody with the supervision skill counts as a supervisor there, whoever placed them: Auto-schedule or a planner."""
    h = rota
    person = h.seed['people'][2]
    h.policy({'kind': 'block_quota', 'starts_on': '2026-10-01', 'ends_on': '2026-11-01', 'metric': 'duties',
              'comparison': 'maximum', 'amount': 1, 'participation': ['staff']}, {'person_id': person})
    publication_id, one, _ = supervised(h, new=new)
    added = change(h, publication_id, one, 'add', person=2)
    sent = send(h, publication_id, added, status=422 if counted else 200)
    assert ('QUOTA_ABOVE_MAXIMUM' in errors(sent, person)) if counted else sent['workspace']['status'] == 'submitted'


def paired(h, new):
    """A trainee named to a supervisor; the new person is a trainee, a colleague or a supervisor."""
    typ = h.configure('assignment_types', {'name': 'Paired duty', 'starts_on': '2020-01-01', 'definition': {
        'requirements': [{'minimum': 2}], 'supervision': {'trainee_category_ids': [h.seed['trainee_category']],
            'capability_id': h.seed['supervisor_capability'], 'trainees_per_supervisor': 1, 'require_pairing': True}}})['record']['id']
    trainee, supervisor, person = h.seed['people']
    for ident in (trainee, *((person,) if new == 'trainee' else ())):
        h.command('coordinator', 'membership.create', {'person_id': ident, 'category_id': h.seed['trainee_category'], 'starts_on': '2020-01-01'})
    if new == 'colleague':
        with transaction(h.app.state.engine, write=True) as db:
            for grant in db.scalars(select(m.CapabilityGrant).where(m.CapabilityGrant.person_id == person,
                    m.CapabilityGrant.capability_id == h.seed['supervisor_capability'])):
                grant.revoked = True
            db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    w = fast_shift(h, fast_workspace(h), *FIRST, typ=typ, people=[
        booked(trainee, FIRST, participation='trainee', supervisor_person_id=supervisor), booked(supervisor, FIRST)])['workspace']
    return trainee, supervisor, person, *issued(h, fast_publish(h, w)['publication_id'])


def replace(h, publication_id, duty, leaving, coming, after=None, status=200, **more):
    return h.command('coordinator', 'publication.change', {'kind': 'replace', 'shift_id': duty['id'], 'person_id': coming,
        'assignment_id': next(p['id'] for p in duty['participants'] if p['person_id'] == leaving),
        'reason': 'Arrange cover for a published duty', **more}, target=publication_id,
        revision=after['workspace']['revision'] if after else None, status=status)


@pytest.mark.parametrize('new, role', [('colleague', 'staff'), ('supervisor', 'supervisor')])
def test_whoever_needs_no_supervisor_does_not_take_over_the_trainees(rota, new, role):  # noqa: F811
    h = rota
    trainee, supervisor, person, publication_id, duty = paired(h, new)
    changed = replace(h, publication_id, duty, trainee, person)
    taken = own_place(h, changed['workspace'], person)
    assert (taken['participation'], taken['supervisor_person_id'], changed['change']['role']) == (role, None, role)
    assert not changed['change']['must_fix'] and changed['change']['supervisor_person_id'] is None
    undone = undo(h, publication_id, changed, changed)
    was = seat(h, undone['workspace'], trainee)
    assert (was['participation'], was['supervisor_person_id']) == ('trainee', supervisor)
    refused = replace(h, publication_id, duty, trainee, person, undone, status=422, supervisor_person_id=supervisor)
    assert refused['error']['code'] == 'SUPERVISOR_SELECTION_INVALID'


def test_a_trainee_who_replaces_a_trainee_gets_a_supervisor_by_name_only(rota):  # noqa: F811
    h = rota
    trainee, supervisor, person, publication_id, duty = paired(h, 'trainee')
    silent = replace(h, publication_id, duty, trainee, person)
    assert seat(h, silent['workspace'], person)['supervisor_person_id'] is None
    assert 'SUPERVISION_PAIRING' in {f['code'] for f in silent['change']['must_fix']}
    assert 'SUPERVISION_PAIRING' in errors(send(h, publication_id, silent, status=422), person)
    undone = undo(h, publication_id, silent, silent)
    for wrong in (trainee, person):  # not there any more, and not themselves
        refused = replace(h, publication_id, duty, trainee, person, undone, status=422, supervisor_person_id=wrong)
        assert refused['error']['code'] == 'SUPERVISOR_SELECTION_INVALID'
    named = replace(h, publication_id, duty, trainee, person, undone, supervisor_person_id=supervisor)
    assert seat(h, named['workspace'], person)['supervisor_person_id'] == supervisor
    assert (named['change']['role'], named['change']['supervisor_person_id'], named['change']['must_fix']) == ('trainee', supervisor, [])
    assert send(h, publication_id, named)['workspace']['status'] == 'submitted'


def listed(h, publication_id, duty, coming, leaving=None):
    """That person as the list of people says, before any change is made."""
    ready = h.command('coordinator', 'publication.changes.prepare', {'reason': 'Look for cover'}, target=publication_id)
    copy = next(s for s in ready['shifts'] if aware(s['start']) == aware(duty['start']))
    reply = h.client('coordinator').post('/api/planner/fill-options', json={
        'workspace_id': ready['workspace']['id'], 'expected_revision': ready['workspace']['revision'], 'shift_id': copy['id'], 'person_id': coming,
        **({'replace_assignment_id': next(p['id'] for p in copy['participants'] if p['person_id'] == leaving)} if leaving else {})})
    assert reply.status_code == 200, reply.text
    [row] = reply.json()['candidates']
    return row


@pytest.mark.parametrize('new', ['colleague', 'supervisor'])
def test_the_list_asks_no_supervisor_for_somebody_who_replaces_a_trainee(rota, new):  # noqa: F811
    h = rota
    trainee, _, person, publication_id, duty = paired(h, new)
    row = listed(h, publication_id, duty, person, trainee)
    assert (row['status'], row['findings'], row.get('supervision')) == ('ok', [], None)


def test_a_trainee_in_the_place_of_a_trainee_keeps_the_supervisor_whom_the_list_proposes(rota):  # noqa: F811
    h = rota
    trainee, supervisor, person, publication_id, duty = paired(h, 'trainee')
    proposal = listed(h, publication_id, duty, person, trainee)['supervision']['proposal']
    assert (proposal['participation'], proposal['supervisor_person_id']) == ('trainee', supervisor)
    kept = replace(h, publication_id, duty, trainee, person, {'workspace': h.get(
        'coordinator', f'/api/publications/{publication_id}/pending-changes')['workspace']}, supervisor_person_id=proposal['supervisor_person_id'])
    taken = own_place(h, kept['workspace'], person)
    assert (taken['participation'], taken['supervisor_person_id'], kept['change']['must_fix'], kept['validation']['valid']) == (
        'trainee', supervisor, [], True)


@pytest.mark.parametrize('joins', ['added', 'instead of the supervisor'])
def test_the_list_counts_a_trainee_as_one_wherever_they_come(rota, joins):  # noqa: F811
    """A limit of one duty as a trainee, and they have one already: the list says so, as the change does."""
    h = rota
    new = h.seed['people'][2]
    h.policy({'kind': 'block_quota', 'starts_on': '2026-10-01', 'ends_on': '2026-11-01', 'metric': 'duties',
              'comparison': 'maximum', 'amount': 1, 'participation': ['trainee']}, {'person_id': new})
    publication_id, one, _ = supervised(h, new='trainee', per_supervisor=2)
    leaving = None if joins == 'added' else sorted(h.seed['people'][:2])[1]
    row = listed(h, publication_id, one, new, leaving)
    assert (row['status'], 'QUOTA_ABOVE_MAXIMUM' in {f['code'] for f in row['findings']}) == ('blocked', True)
