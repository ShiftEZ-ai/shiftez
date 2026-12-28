"""Supervision in the list of changes to a published rota."""
from datetime import date, timedelta

import pytest

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts import schemas as s
from packages.domain import validation as v
from .governance_support import identity, swap_automation, transition

OLD, OTHER = ('2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00'), ('2026-10-07T08:00:00+02:00', '2026-10-07T12:00:00+02:00')
LATER = '2026-10-08T08:00:00+02:00', '2026-10-08T12:00:00+02:00'


@pytest.fixture(params=['h', pytest.param('pg', marks=pytest.mark.postgres)], ids=['sqlite', 'postgresql'])
def store(request):
    return request.getfixturevalue(request.param)


class Published:
    """A published rota: a ward round with a trainee, and a clinic that has nothing to do with it."""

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
        return {'purpose': 'staffed', 'requirements': [{'minimum': 0, **requirement}], 'supervision': ranks and {
            'trainee_category_ids': ranks, 'capability_id': skill or self.skill, 'trainees_per_supervisor': each, 'require_pairing': False}}

    def issue(self, definition, people, *later, clinic=None, role='staff'):
        h, new = self.h, {'starts_on': '2020-01-01'}

        def on(times, ids):
            return [{'person_id': person, 'start': times[0], 'end': times[1],
                     'participation': 'staff' if person == self.lead else role} for person in ids]
        self.duty = h.configure('assignment_types', {**new, 'name': 'Ward round', 'definition': definition})['record']
        self.clinic = h.configure('assignment_types', {**new, 'name': 'Clinic', 'definition': clinic or self.definition()})['record']
        rota = h.shift(h.workspace('Issued rota'), *OLD, people=on(OLD, people), typ=self.duty['id'])['workspace']
        rota = h.shift(rota, *OTHER, people=[self.clinicians[0]], typ=self.clinic['id'])['workspace']
        for people_then in later:
            rota = h.shift(rota, *LATER, people=on(LATER, people_then), typ=self.duty['id'])['workspace']
        self.publication = h.publish(rota)['publication_id']

    def change(self, definition, **values):
        fields = s.CATALOGUE_SCHEMAS['assignment_types'].model_fields
        self.duty = self.h.configure('assignment_types', {**{key: self.duty[key] for key in fields if key in self.duty},
                                                          'definition': definition, **values}, self.duty['id'], self.duty['revision'])['record']

    def rows(self, duty):
        return sorted((row for row in self.h.get('coordinator', '/api/publications/' + self.publication)['snapshot']['shifts']
                       if row['assignment_type_id'] == duty['id']), key=lambda row: row['start'])

    def row(self, duty):
        return self.rows(duty)[0]

    def drafted(self, *people):
        """The same session with these people in an amendment draft, sent for review."""
        draft = self.h.workspace('Synthetic amendment', base=self.publication)
        row = next(row for row in self.h.detail(draft)['shifts'] if row['assignment_type_id'] == self.duty['id'])
        saved = self.h.command('coordinator', 'shift.update', {
            **{key: row[key] for key in ('assignment_type_id', 'location_id', 'service_ids', 'start', 'end', 'attributes')},
            'workspace_id': draft['id'], 'shift_id': row['id'], 'override_reason': 'Change of plan',
            'participants': [{'person_id': person, 'start': row['start'], 'end': row['end']} for person in people]},
            revision=draft['revision'], status=(200, 422))
        return saved if 'error' in saved else self.h.command('coordinator', 'workspace.submit', {'reason': 'Review the change'},
            draft['id'], saved['workspace']['revision'], status=(200, 422))

    def send(self, *changes):
        """Collects the changes and sends them for review."""
        revision = None
        for change in changes:
            revision = self.h.command('coordinator', 'publication.change', {**change, 'reason': 'Change of plan'}, target=self.publication,
                                      revision=revision)['workspace']['revision']
        return self.h.command('coordinator', 'publication.changes.submit', {'reason': 'Review the change'}, target=self.publication,
                              revision=revision, status=(200, 422))

    def absent(self, duty, person):
        row = self.row(duty)
        booking, = (p['id'] for p in row['participants'] if p['person_id'] == person)
        return {'kind': 'absence', 'shift_id': row['id'], 'assignment_id': booking, 'absence_reason': 'Sick'}

    def joins(self, duty, person):
        return {'kind': 'add', 'shift_id': self.row(duty)['id'], 'person_id': person}

    def unrelated(self):
        return {**self.absent(self.clinic, self.clinicians[0]), 'kind': 'replace', 'person_id': self.clinicians[1], 'absence_reason': ''}


def after(h, name):
    """Who needs a supervisor in the published rota and by the duty type, and by which skill."""
    clinic = Published(h)
    rank, other = [clinic.rank], [clinic.other_rank]
    issued, today = {'rank added': (clinic.definition(other), clinic.definition(other + rank)),
                     'ranks replaced': (clinic.definition(other), clinic.definition(rank)),
                     'skill changed': (clinic.definition(other), clinic.definition(rank, clinic.other_skill)),
                     'newly supervised': (clinic.definition(), clinic.definition(rank))}[name]
    clinic.issue(issued, [clinic.trainee])
    clinic.change(today)
    if name == 'skill changed':
        h.command('credentialer', 'grant.create', {'person_id': clinic.lead, 'capability_id': clinic.other_skill,
                                                   'starts_on': '2020-01-01', 'evidence': 'Synthetic certificate'})
    return clinic


CHANGED = ['rank added', 'ranks replaced', 'skill changed']


@pytest.mark.parametrize('beside', [False, True], ids=['alone', 'beside-another-change'])
@pytest.mark.parametrize('change', ['the trainee is absent', 'a supervisor joins'])
@pytest.mark.parametrize('name', [*CHANGED, 'newly supervised'])
def test_supervision_of_the_sessions_in_a_list_of_changes(store, name, change, beside):
    clinic = after(store, name)
    changed = clinic.absent(clinic.duty, clinic.trainee) if change == 'the trainee is absent' else clinic.joins(clinic.duty, clinic.lead)
    sent = clinic.send(*([clinic.unrelated()] if beside else []), changed)
    assert 'error' not in sent, sent
    # The approver reads that this session is checked by the duty type as it is today.
    causes = store.get('approver', f"/api/workspaces/{sent['workspace']['id']}/fix-list")['causes']
    said = [cause['sentence'] for cause in causes if 'supervision it asks for today' in cause['sentence']]
    assert len(said) == (name in CHANGED) and not [cause for cause in causes if cause['level'] == 'must']
    approved = store.lifecycle(sent['workspace'], 'approve', 'approver')['workspace']
    publication = store.lifecycle(approved, 'publish')['publication_id']
    now, = (row for row in store.get('coordinator', '/api/publications/' + publication)['snapshot']['shifts']
            if row['assignment_type_id'] == clinic.duty['id'])
    assert {p['person_id'] for p in now['participants']} == (set() if 'absent' in change else {clinic.trainee, clinic.lead})


@pytest.mark.parametrize('name', [*CHANGED, 'newly supervised'])
def test_a_second_trainee_without_a_supervisor_is_refused(store, name):
    clinic = after(store, name)
    refused = clinic.send(clinic.joins(clinic.duty, clinic.second))['error']
    assert refused['code'] == 'VALIDATION_FAILED'
    assert {row['code'] for row in refused['details']['findings'] if row['severity'] == 'error'} == {'SUPERVISION_GAP'}


@pytest.mark.parametrize('name', CHANGED)
def test_a_session_the_list_does_not_change_stays_as_it_was(store, name):
    clinic = after(store, name)
    sent = clinic.send(clinic.unrelated())
    assert 'error' not in sent
    check = sent['workspace']['validation']
    # What it lacks by today's rules is shown as older; nothing of it counts against this change.
    assert check['stopping_count'] == 0 and 'TODAYS_SUPERVISION' not in {row['code'] for row in check['findings']}
    assert all(row['already_published'] for row in check['findings'] if row['code'] == 'SUPERVISION_GAP')


MILDER = {'no supervision any more': None, 'more trainees for one supervisor': 2, 'no limit any more': 'any'}


def less(h, name, *later, role='staff'):
    """One trainee for each supervisor in the published rota, and what the duty type asks for."""
    clinic, each = Published(h), MILDER[name]
    clinic.issue(clinic.definition([clinic.rank], each=1), [clinic.trainee, clinic.lead], *(people(clinic) for people in later), role=role)
    clinic.change(clinic.definition(each and [clinic.rank], each=None if each == 'any' else each))
    return clinic


def refusals(reply):
    return {row['code'] for row in reply['error']['details']['findings'] if row['severity'] == 'error'} if 'error' in reply else set()


@pytest.mark.parametrize('name', MILDER)
def test_the_supervision_that_is_followed_is_said(store, name):
    clinic = less(store, name)
    sent = clinic.send(clinic.joins(clinic.duty, clinic.second))
    assert 'error' not in sent, sent
    causes = store.get('approver', f"/api/workspaces/{sent['workspace']['id']}/fix-list")['causes']
    assert [cause['level'] for cause in causes if 'asks for less supervision' in cause['sentence']] == ['could']
    approved = store.lifecycle(sent['workspace'], 'approve', 'approver')['workspace']
    assert 'publication_id' in store.lifecycle(approved, 'publish')


@pytest.mark.parametrize('name', [*CHANGED, 'newly supervised', *MILDER])
def test_the_list_answers_as_an_amendment_draft_does(store, name):
    clinic = less(store, name) if name in MILDER else after(store, name)
    people = [person['person_id'] for person in clinic.row(clinic.duty)['participants']]
    drafted = clinic.drafted(*people, clinic.second)
    listed = clinic.send(clinic.joins(clinic.duty, clinic.second))
    assert refusals(listed) == refusals(drafted) == (set() if name in MILDER else {'SUPERVISION_GAP'})


@pytest.mark.parametrize('active', [False, True], ids=['archived', 'outside its dates'])
def test_supervision_of_a_duty_type_that_is_not_in_use(store, active):
    """There is no supervision of today for these sessions, so the published one stays."""
    clinic = Published(store)
    clinic.issue(clinic.definition([clinic.rank], each=1), [clinic.trainee, clinic.lead])
    clinic.change(clinic.definition(), active=active)
    if active:  # saving refuses dates that leave a session out; stored ones may still do so
        with transaction(store.app.state.engine, write=True) as db:
            db.get(m.AssignmentType, clinic.duty['id']).ends_on = date(2026, 10, 2)
            db.get(m.Organisation, store.seed['organisation_id']).input_revision += 1
    refused = clinic.send(clinic.joins(clinic.duty, clinic.second))
    assert 'SUPERVISION_GAP' in refusals(refused) and 'TODAYS_SUPERVISION' not in str(refused)


def test_supervision_is_checked_at_each_step_of_the_review(store):
    clinic = less(store, 'no supervision any more')
    sent = clinic.send(clinic.joins(clinic.duty, clinic.second))['workspace']
    clinic.change(clinic.definition([clinic.rank], each=1))
    refused = store.lifecycle(sent, 'approve', 'approver', status=(200, 409, 422))
    assert refused['error']['code'] in {'STALE_INPUTS', 'VALIDATION_FAILED'}


@pytest.mark.parametrize('role', ['staff', 'trainee'])
@pytest.mark.parametrize('kind', ['move', 'swap'])
def test_supervision_of_both_sessions_of_a_move_or_a_swap(store, kind, role):
    """The second trainee has the later session with a supervisor. Both sessions change, both follow their duty type,
    also where the rota names the trainees as such."""
    clinic = less(store, 'no supervision any more', lambda c: [c.second, c.lead], role=role)
    first, later = clinic.rows(clinic.duty)
    booked = {(row['id'], p['person_id']): p['id'] for row in (first, later) for p in row['participants']}
    change = {'kind': kind, 'shift_id': later['id'], 'assignment_id': booked[later['id'], clinic.second], 'target_shift_id': first['id'],
              **({'target_assignment_id': booked[first['id'], clinic.trainee]} if kind == 'swap' else {})}
    sent = clinic.send(change)
    assert 'error' not in sent, sent
    milder = {row['shift_id'] for row in sent['workspace']['validation']['findings'] if row['code'] == 'TODAYS_SUPERVISION_MILDER'}
    assert len(milder) == 2


def test_two_duty_types_in_one_list_each_follow_their_own_supervision(store):
    """One type asks for nothing, the other one wants this rank supervised."""
    clinic = Published(store)
    clinic.issue(clinic.definition([clinic.rank], each=1), [clinic.trainee, clinic.lead], clinic=clinic.definition([clinic.other_rank]))
    clinic.change(clinic.definition())
    ward, clinic.duty = clinic.duty, clinic.clinic
    clinic.change(clinic.definition([clinic.rank]))
    refused = clinic.send(clinic.joins(ward, clinic.second), clinic.joins(clinic.duty, clinic.second))
    assert refusals(refused) == {'SUPERVISION_GAP'}
    revision = store.get('coordinator', f'/api/publications/{clinic.publication}/pending-changes')
    findings = {(row['shift_id'], row['code']) for row in revision['workspace']['validation']['findings'] if 'SUPERVISION' in row['code']}
    now = {row['assignment_type_id']: row['id'] for row in store.detail(revision['workspace'])['shifts']}
    assert findings == {(now[ward['id']], 'TODAYS_SUPERVISION_MILDER'), (now[clinic.duty['id']], 'TODAYS_SUPERVISION'),
                        (now[clinic.duty['id']], 'SUPERVISION_GAP')}


def test_a_trainee_who_joins_needs_the_programme_that_is_asked_for(store):
    """A trainee without a programme is refused; the others go through to publication."""
    clinic = Published(store)
    supervised = clinic.definition([clinic.rank], each=2)
    clinic.issue(supervised, [clinic.trainee, clinic.lead])
    clinic.change({**supervised, 'supervision': {**supervised['supervision'], 'programme_required': True}})
    assert 'NOT_ELIGIBLE' in refusals(clinic.send(clinic.joins(clinic.duty, clinic.second)))


def test_a_trainee_with_a_programme_joins_and_the_warning_names_no_lesser_supervision(store):
    clinic = Published(store)
    supervised = clinic.definition([clinic.rank], each=2)
    clinic.issue(supervised, [clinic.lead])
    clinic.change({**supervised, 'supervision': {**supervised['supervision'], 'programme_required': True}})
    programme = store.configure('programmes', {'name': 'Synthetic programme', 'starts_on': '2020-01-01'})['record']['id']
    store.configure('programme_memberships', {'person_id': clinic.second, 'programme_id': programme, 'starts_on': '2020-01-01', 'ends_on': '2027-12-31'}, role='coordinator')
    sent = clinic.send(clinic.joins(clinic.duty, clinic.second))
    assert 'error' not in sent, sent
    causes = store.get('approver', f"/api/workspaces/{sent['workspace']['id']}/fix-list")['causes']
    said = [cause['sentence'] for cause in causes if 'supervision it asks for today' in cause['sentence']]
    assert len(said) == 1 and 'less' not in said[0]
    approved = store.lifecycle(sent['workspace'], 'approve', 'approver')['workspace']
    assert 'publication_id' in store.lifecycle(approved, 'publish')


@pytest.mark.parametrize('kind', ['give', 'exchange'])
def test_supervision_in_a_swap_between_colleagues(store, kind):
    """A swap is no list of changes: it keeps the stricter supervision of both versions, and passes where that is met."""
    if kind == 'exchange':
        clinic = less(store, 'more trainees for one supervisor', lambda c: [c.second, c.lead])
        to = clinic.second
    else:
        clinic = after(store, 'rank added')
        to = clinic.lead
    swap_automation(store, prepare=False, publish=False)
    identity(store, 'colleague', ['staff'], to)
    mine, *theirs = [next(p['id'] for p in row['participants'] if p['person_id'] != clinic.lead) for row in clinic.rows(clinic.duty)]
    row = store.command('staff', 'swap.offer', {'publication_id': clinic.publication, 'assignment_id': mine, 'recipient_person_id': to,
        'expires_at': (m.now() + timedelta(days=1)).isoformat(), 'reason': 'Synthetic hand-over', 'kind': kind})['swap']
    row = transition(store, row, *(('accept', 'colleague') if kind == 'give' else
                                   ('counteroffer', 'colleague', {'assignment_id': theirs[0], 'reason': 'This one instead'})))['swap']
    sent = store.lifecycle(transition(store, transition(store, row, 'confirm')['swap'], 'prepare', 'coordinator')['workspace'], 'submit')['workspace']
    assert not [f for f in sent['validation']['findings'] if f['code'].startswith('TODAYS_SUPERVISION')]
    approved = store.lifecycle(sent, 'approve', 'approver')['workspace']
    assert 'publication_id' in store.lifecycle(approved, 'publish')


BASE = {'trainee_category_ids': ['rank'], 'capability_id': 'skill', 'trainees_per_supervisor': 2, 'require_pairing': False}
OF_TWO, PAIRED = {**BASE, 'trainee_category_ids': ['rank', 'other']}, {**BASE, 'require_pairing': True}


@pytest.mark.parametrize('issued,today,said', [
    (BASE, {**BASE, 'programme_required': True}, 'TODAYS_SUPERVISION'),
    (BASE, {**BASE, 'trainees_per_supervisor': 1}, None),
    (BASE, PAIRED, None),
    (PAIRED, {**BASE, 'trainees_per_supervisor': 1}, 'TODAYS_SUPERVISION'),
    (OF_TWO, BASE, 'TODAYS_SUPERVISION'),
    ({**BASE, 'programme_required': True}, {**BASE, 'trainees_per_supervisor': 1}, 'TODAYS_SUPERVISION'),
    (BASE, {**BASE, 'trainees_per_supervisor': 3}, 'TODAYS_SUPERVISION_MILDER'),
    (BASE, {**BASE, 'trainees_per_supervisor': None}, 'TODAYS_SUPERVISION_MILDER'),
    (PAIRED, BASE, 'TODAYS_SUPERVISION_MILDER'),
    ({**BASE, 'programme_required': True}, BASE, 'TODAYS_SUPERVISION_MILDER'),
    (BASE, None, 'TODAYS_SUPERVISION_MILDER')])
def test_less_supervision_is_said_only_where_no_part_asks_for_more(issued, today, said):
    typ = {'id': 't', 'revision': 2, 'definition': {'requirements': [], 'supervision': today}, 'active': True, 'starts_on': '2020-01-01', 'ends_on': None}
    session = {'id': 's', 'workspace_id': 'w', 'assignment_type_id': 't', 'type_revision': 1, 'start': OLD[0], 'end': OLD[1],
               'type_snapshot': {'definition': {'requirements': [], 'supervision': issued}}}
    data = {'types': {'t': typ}, 'organisation': {'timezone': 'Etc/GMT-2'},
            'workspace': {'id': 'w', 'status': 'draft', 'base_publication_id': 'p'}}
    data['_draft_type_safety'] = v.prepare_draft_type_safety(data, [session])
    if waiting := v.with_other_supervision_today(data, [session]):
        v.check_by_todays_supervision(data, waiting)
    assert data.get('_todays_supervision', {}).get('s') == said
