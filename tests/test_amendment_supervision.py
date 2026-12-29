"""An amendment names supervision that is missing in a session of the published rota, also where it does not change it."""
from datetime import timedelta
from types import SimpleNamespace

import pytest

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services.swaps import NO_SUPERVISOR, refused_preparation
from packages.contracts import schemas as s
from .governance_support import identity
from .test_older_problems_stop import switch_older_problems
from .test_staff_swaps import ordered_clock

OLD, OTHER = ('2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00'), ('2026-10-07T08:00:00+02:00', '2026-10-07T12:00:00+02:00')


@pytest.fixture(params=['h', pytest.param('pg', marks=pytest.mark.postgres)], ids=['sqlite', 'postgresql'])
def store(request):
    return request.getfixturevalue(request.param)


class Published:
    """A published rota: the ward round with trainees (and a lead), and a clinic that has nothing to do with them."""

    def __init__(self, h):
        self.h = h
        self.trainee, self.second, self.lead = h.seed['people']
        self.rank, self.skill = h.seed['trainee_category'], h.seed['supervisor_capability']
        with transaction(h.app.state.engine, write=True) as db:
            for row in db.query(m.Membership).filter(m.Membership.person_id.in_((self.trainee, self.second))):
                row.category_id = self.rank
        self.other_rank = h.configure('categories', {'name': 'Another rank', 'starts_on': '2020-01-01'})['record']['id']
        self.other_skill = h.configure('capabilities', {'name': 'Another skill', 'starts_on': '2020-01-01'})['record']['id']
        self.clinicians = [h.configure('people', {'display_name': f'Synthetic Clinician {n}'})['record']['id'] for n in (1, 2)]
        with transaction(h.app.state.engine, write=True) as db:  # they may work where the lead may
            for model in (m.Membership, m.Eligibility):
                for row in db.query(model).filter(model.person_id == self.lead).all():
                    values = {c.key: getattr(row, c.key) for c in model.__table__.columns
                              if c.key not in ('id', 'seq', 'created_at', 'person_id')}
                    db.add_all(model(id=m.uid(), person_id=person, **values) for person in self.clinicians)
            db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1

    def definition(self, ranks=None, skill=None, each=None, **requirement):
        return {'purpose': 'staffed', 'requirements': [{'minimum': 1, **requirement}], 'supervision': ranks and {
            'trainee_category_ids': ranks, 'capability_id': skill or self.skill, 'trainees_per_supervisor': each, 'require_pairing': False}}

    def issue(self, definition, people):
        h, new = self.h, {'starts_on': '2020-01-01'}
        self.duty = h.configure('assignment_types', {**new, 'name': 'Ward round', 'definition': definition})['record']
        self.clinic = h.configure('assignment_types', {**new, 'name': 'Clinic', 'definition': self.definition()})['record']
        rota = h.shift(h.workspace('Issued rota'), *OLD, people=people, typ=self.duty['id'])['workspace']
        rota = h.shift(rota, *OTHER, people=[self.clinicians[0]], typ=self.clinic['id'])['workspace']
        self.publication = h.publish(rota)['publication_id']

    def change(self, definition, **values):
        fields = s.CATALOGUE_SCHEMAS['assignment_types'].model_fields
        self.h.configure('assignment_types', {**{key: self.duty[key] for key in fields if key in self.duty},
                                              'definition': definition, **values}, self.duty['id'], self.duty['revision'])

    def amend(self):
        """An amendment that changes only the clinic."""
        rota = self.h.workspace('Amendment', base=self.publication)
        assert 'error' not in self.seat(rota, self.clinic, self.clinicians[1])
        return rota

    def seat(self, rota, duty, *people, status=200):
        detail = self.h.detail(rota)
        row, = (row for row in detail['shifts'] if row['assignment_type_id'] == duty['id'])
        return self.h.command('coordinator', 'shift.update', {
            **{key: row[key] for key in ('assignment_type_id', 'location_id', 'service_ids', 'start', 'end', 'attributes')},
            'workspace_id': rota['id'], 'shift_id': row['id'], 'override_reason': 'Change of plan', 'participants': [
                {'person_id': person, 'start': row['start'], 'end': row['end'],
                 'participation': 'supervisor' if person == self.lead else 'staff'} for person in people]},
            revision=detail['workspace']['revision'], status=status)

    def step(self, rota, action, role='coordinator', status=200):
        return self.h.lifecycle(self.h.detail(rota)['workspace'], action, role, status=status)

    def published(self, rota):
        self.step(rota, 'submit')
        self.step(rota, 'approve', 'approver')
        return self.step(rota, 'publish')['publication_id']


def case(clinic, name):
    """The settings when the rota was issued, today's, and who stands there."""
    rank, other, each = [clinic.rank], [clinic.other_rank], [clinic.trainee, clinic.second, clinic.lead]
    return {'rank added': (clinic.definition(other), clinic.definition(other + rank), [clinic.trainee]),
            'ranks replaced': (clinic.definition(other), clinic.definition(rank), [clinic.trainee]),
            'skill changed': (clinic.definition(rank), clinic.definition(rank, clinic.other_skill), [clinic.trainee, clinic.lead]),
            'newly supervised': (clinic.definition(), clinic.definition(rank), [clinic.trainee]),
            'fewer trainees each': (clinic.definition(rank, each=2), clinic.definition(rank, each=1), each)}[name]


CASES = ['rank added', 'ranks replaced', 'skill changed', 'newly supervised', 'fewer trainees each']


@pytest.mark.parametrize('name', CASES)
def test_an_amendment_elsewhere_names_the_session_without_its_supervisor(store, name):
    """Where older problems stop a change (#4952)."""
    clinic = Published(store)
    issued, today, people = case(clinic, name)
    clinic.issue(issued, people)
    clinic.change(today)
    rota = clinic.amend()
    switch_older_problems(store, True)
    cause, = (row for row in store.get('coordinator', f"/api/workspaces/{rota['id']}/fix-list")['causes'] if row['level'] == 'must')
    assert cause['sentence'] == ("Ward round, 5 Oct 2026: a trainee needs a supervisor under today's settings of the duty type. "
                                 'Add a supervisor there or take the trainee off.')
    assert not cause['acknowledgeable']
    refused = clinic.step(rota, 'submit', status=422)['error']
    assert refused['code'] == 'VALIDATION_FAILED' and refused['message'] == (
        f"This problem is older than your change: {cause['sentence']} Repair it in this change, or ask an admin to let changes pass beside older problems.")


def test_an_amendment_elsewhere_goes_out_with_the_missing_supervisor_named_beside_it(store):
    clinic = Published(store)
    issued, today, people = case(clinic, 'newly supervised')
    clinic.issue(issued, people)
    clinic.change(today)
    rota = clinic.amend()
    cause, = store.get('coordinator', f"/api/workspaces/{rota['id']}/fix-list")['causes']
    assert cause['already_published'] and cause['level'] != 'must' and 'Ward round' in str(cause['sentence']) + str(cause['meta'])
    assert clinic.published(rota) != clinic.publication


@pytest.mark.parametrize('way', ['a supervisor joins', 'the trainees leave'])
@pytest.mark.parametrize('name', CASES)
def test_the_same_amendment_can_put_it_right(store, name, way):
    clinic = Published(store)
    issued, today, people = case(clinic, name)
    clinic.issue(issued, people)
    clinic.change(today)
    rota = clinic.amend()
    if way == 'the trainees leave':
        clinic.seat(rota, clinic.duty, clinic.clinicians[0] if clinic.lead not in people else clinic.lead)
    else:
        if name == 'skill changed':
            store.command('credentialer', 'grant.create', {'person_id': clinic.lead, 'capability_id': clinic.other_skill,
                'starts_on': '2020-01-01', 'evidence': 'Synthetic certificate'})
        clinic.seat(rota, clinic.duty, clinic.trainee, clinic.lead)
    assert clinic.published(rota) != clinic.publication


@pytest.mark.parametrize('change', ['target', 'name', 'colour', 'a rank that nobody there has', 'nothing'])
def test_other_settings_of_the_duty_type_stop_no_amendment(store, change):
    clinic = Published(store)
    issued = clinic.definition([clinic.other_rank], target=1)
    clinic.issue(issued, [clinic.trainee])
    if change != 'nothing':
        third = store.configure('categories', {'name': 'Third rank', 'starts_on': '2020-01-01'})['record']['id']
        clinic.change({'target': clinic.definition([clinic.other_rank], target=3), 'colour': {**issued, 'colour': 'blue'},
                       'a rank that nobody there has': clinic.definition([clinic.other_rank, third], target=1)}.get(change, issued),
                      **({'name': 'Morning round'} if change == 'name' else {}))
    rota = clinic.amend()
    assert store.get('coordinator', f"/api/workspaces/{rota['id']}/fix-list")['causes'] == []
    assert clinic.published(rota) != clinic.publication


@pytest.fixture
def before_the_duties(monkeypatch):
    with ordered_clock(monkeypatch):
        yield


def test_colleagues_read_who_has_to_act_when_their_swap_waits_for_a_supervisor(before_the_duties, store):
    """They agreed on duties of their own; the missing supervisor is in a session of somebody else. It waits only where older problems
    stop a change."""
    clinic = Published(store)
    issued, today, people = case(clinic, 'newly supervised')
    clinic.issue(issued, people)
    clinic.change(today)
    for name, person in zip(('staff_two', 'staff_three'), clinic.clinicians):
        identity(store, name, ['staff'], person)
    duty, = (row for row in store.get('coordinator', '/api/publications/' + clinic.publication)['snapshot']['shifts']
             if row['assignment_type_id'] == clinic.clinic['id'])
    switch_older_problems(store, True)
    row = store.command('staff_two', 'swap.offer', {'publication_id': clinic.publication, 'kind': 'give', 'reason': 'A family event',
        'assignment_id': duty['participants'][0]['id'], 'recipient_person_id': clinic.clinicians[1],
        'expires_at': (m.now() + timedelta(days=1)).isoformat()})['swap']
    for role, action in (('staff_three', 'accept'), ('staff_two', 'confirm')):
        row = store.command(role, 'swap.' + action, {'reason': 'Agreed'}, row['id'], row['revision'])['swap']
    message = 'Swaps wait until the rota has been corrected.'
    assert row['prepare_refusal'] == {'code': 'SWAP_WAITS', 'message': message}
    with transaction(store.app.state.engine) as db:
        assert [event.reason for event in db.query(m.SwapEvent).filter_by(swap_id=row['id'], action='prepare_refused')] == [message]


def test_a_swap_that_leaves_a_session_without_its_supervisor_asks_nothing_of_the_colleagues():
    def read(*codes, **more):
        rows = [{'code': code, 'severity': 'error', **more} for code in codes]
        return refused_preparation(SimpleNamespace(code='VALIDATION_FAILED', message='Fix this first.', details={'findings': rows}))
    assert read('SUPERVISION_GAP', 'SUPERVISION_PAIRING') == {'code': 'ROTA_NEEDS_REPAIR',
        'message': 'A session of this rota needs a supervisor first. Your coordinator has to repair it.'}
    assert read('SUPERVISION_GAP', 'MIN_REST')['message'] == 'This rota does not pass its checks with the swap. Your coordinator can see why and decide.'
    assert read('SUPERVISION_GAP', already_published=True)['code'] == 'SWAP_WAITS'


@pytest.mark.parametrize('code', ['STALE_INPUTS', 'STALE_APPROVAL', 'INTERNAL_FAILURE'])
def test_refused_preparation_reduces_non_staff_safe_errors_to_safe_words(code):
    refusal = refused_preparation(SimpleNamespace(code=code, message='Private validation detail', details=None))
    assert refusal == {'code': code, 'message': 'This rota does not pass its checks with the swap. Your coordinator can see why and decide.'}


def test_refused_preparation_keeps_the_safe_no_supervisor_reason():
    refusal = refused_preparation(SimpleNamespace(code='SWAP_INVALID', message=NO_SUPERVISOR, details=None))
    assert refusal == {'code': 'SWAP_INVALID', 'message': NO_SUPERVISOR}


def test_refused_preparation_keeps_a_continuation_wait_reason():
    refusal = refused_preparation(SimpleNamespace(code='SWAP_INVALID', message='Swaps wait until the rota has been corrected.', details=None))
    assert refusal == {'code': 'SWAP_WAITS', 'message': 'Swaps wait until the rota has been corrected.'}


@pytest.mark.parametrize('chosen', [False, True], ids=['the role by rank', 'the role by a planner'])
def test_a_session_cut_shorter_keeps_its_older_problem_whoever_gave_the_roles(store, chosen):
    """Saving a session again keeps no role that nobody chose. The people on it are what they were, and so is the missing supervisor."""
    ward = Published(store)
    grant = store.command('credentialer', 'grant.create', {'person_id': ward.lead, 'capability_id': ward.other_skill, 'starts_on': '2020-01-01',
                                                          'evidence': 'Synthetic certificate'})['record']
    duty = store.configure('assignment_types', {'starts_on': '2020-01-01', 'name': 'Ward round',
                                                'definition': ward.definition([ward.rank], ward.other_skill)})['record']['id']
    rota = store.shift(store.workspace('Issued rota'), *OLD, people=[ward.trainee, ward.lead], typ=duty)['workspace']
    with transaction(store.app.state.engine, write=True) as db:  # as Auto-schedule places them, or as a planner chose
        for seat in db.query(m.Assignment).filter(m.Assignment.shift_id.in_(row['id'] for row in store.detail(rota)['shifts'])):
            seat.participation = 'trainee' if seat.person_id == ward.trainee else 'supervisor'
            seat.source = 'manual' if chosen else 'auto_schedule'
        db.get(m.Organisation, store.seed['organisation_id']).input_revision += 1
    publication = store.publish(store.detail(rota)['workspace'])['publication_id']
    store.command('credentialer', 'grant.revoke', {'ends_on': '2026-10-01', 'reason': 'Synthetic end'}, grant['id'], grant['revision'])
    draft = store.workspace('Amendment', base=publication)
    row, = store.detail(draft)['shifts']
    end = OLD[1].replace('12:00', '11:00')
    saved = store.command('coordinator', 'shift.update', {
        **{key: row[key] for key in ('assignment_type_id', 'location_id', 'service_ids', 'start', 'attributes')}, 'end': end,
        'workspace_id': draft['id'], 'shift_id': row['id'], 'participants': [
            {'person_id': p['person_id'], 'start': row['start'], 'end': end, 'participation': p['participation']} for p in row['participants']]},
        revision=draft['revision'])['workspace']
    roles = {p['person_id']: p['participation'] for p in store.detail(saved)['shifts'][0]['participants']}
    assert roles[ward.trainee] == ('trainee' if chosen else 'staff'), 'what is stored tells nothing about who changed'
    sent = store.lifecycle(saved, 'submit')['workspace']
    assert [f.get('already_published') for f in sent['validation']['findings'] if f['code'] == 'SUPERVISION_GAP'] == [True]
