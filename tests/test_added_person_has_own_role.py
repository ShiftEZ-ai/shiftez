"""Add on a published duty: the new person has their own role there, by rank and skills, as Auto-schedule decides it."""
import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from .test_added_person_starts_without_overtime import seat
from .test_reason_stays_with_its_person import FIRST, SECOND, change, errors, issued, rota, send  # noqa: F401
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


def codes(reply):
    return {f['code'] for f in reply['validation']['findings'] if f['severity'] == 'error'}


@pytest.mark.parametrize('new, role', [('trainee', 'trainee'), ('colleague', 'staff'), ('supervisor', 'supervisor')])
@pytest.mark.parametrize('first', [True, False], ids=['beside a trainee', 'empty duty'])
def test_an_added_person_has_their_own_role(rota, first, new, role):  # noqa: F811
    h = rota
    publication_id, one, _ = supervised(h, first=first, new=new, per_supervisor=2)
    added = change(h, publication_id, one, 'add', person=2)
    assert seat(h, added['workspace'], h.seed['people'][2])['participation'] == role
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
