"""A trainee and a colleague exchange their published duties step by step in the change list: each ends in their own role."""
import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from packages.domain.supervision_teams import shown_role
from .test_added_person_has_own_role import booked, own_places
from .test_reason_stays_with_its_person import FIRST, SECOND, issued, manual_swaps, rota, send  # noqa: F401
from .unit_seed import fast_publish, fast_shift, fast_workspace


def exchange_world(h, *, overtime=False):
    """The trainee with a named supervisor on the first duty, the colleague beside the same supervisor on the second."""
    manual_swaps(h)
    trainee, colleague, supervisor = h.seed['people'][:3]
    h.command('coordinator', 'membership.create', {'person_id': trainee, 'category_id': h.seed['trainee_category'], 'starts_on': '2020-01-01'})
    with transaction(h.app.state.engine, write=True) as db:
        for grant in db.scalars(select(m.CapabilityGrant).where(m.CapabilityGrant.person_id == colleague,
                                                                m.CapabilityGrant.capability_id == h.seed['supervisor_capability'])):
            grant.revoked = True
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    typ = h.configure('assignment_types', {'name': 'Paired duty', 'starts_on': '2020-01-01', 'definition': {'supervision': {
        'trainee_category_ids': [h.seed['trainee_category']], 'capability_id': h.seed['supervisor_capability'],
        'trainees_per_supervisor': 1, 'require_pairing': True}}})['record']['id']
    w = fast_shift(h, fast_workspace(h), *FIRST, typ=typ, people=[
        booked(trainee, FIRST, participation='trainee', supervisor_person_id=supervisor, overtime=overtime),
        booked(supervisor, FIRST, participation='supervisor')])['workspace']
    w = fast_shift(h, w, *SECOND, typ=typ, people=[booked(colleague, SECOND), booked(supervisor, SECOND, participation='supervisor')])['workspace']
    return trainee, colleague, supervisor, *issued(h, fast_publish(h, w)['publication_id'])


@pytest.mark.parametrize('way', ['replace', 'add and take off'])
def test_one_after_the_other_both_have_their_own_role_after_publication(rota, way):  # noqa: F811
    h = rota
    trainee, colleague, supervisor, publication_id, one, two = exchange_world(h, overtime=True)

    def step(kind, duty, after, *, off=None, comes=None, **more):
        return h.command('coordinator', 'publication.change', {'kind': kind, 'shift_id': duty['id'], 'reason': 'Exchange two duties',
            **({'assignment_id': next(p['id'] for p in duty['participants'] if p['person_id'] == off)} if off else {}),
            **({'person_id': comes} if comes else {}), **more}, target=publication_id,
            revision=after['workspace']['revision'] if after else None)

    named = {'supervisor_person_id': supervisor}
    if way == 'replace':
        last = step('replace', one, None, off=trainee, comes=colleague)
        last = step('replace', two, last, off=colleague, comes=trainee, **named)
    else:
        last = step('add', one, None, comes=colleague)
        last = step('add', two, last, comes=trainee, **named)
        last = step('absence', one, last, off=trainee)
        last = step('absence', two, last, off=colleague)
    assert last['validation']['valid'], last['validation']['findings']
    candidate = h.lifecycle(send(h, publication_id, last)['workspace'], 'approve', 'approver')['workspace']
    _, first, second = issued(h, h.lifecycle(candidate, 'publish')['publication_id'])
    shown = [{p['person_id']: (shown_role(p), p['supervisor_person_id'], p['overtime']) for p in duty['participants']}
              for duty in (first, second)]
    assert shown == [{colleague: ('staff', None, False), supervisor: ('supervisor', None, False)},
                     {trainee: ('trainee', supervisor, False), supervisor: ('supervisor', None, False)}]
    assert shown == [{person: (p['participation'], p['supervisor_person_id'], p['overtime']) for person, p in duty.items()}
                     for duty in own_places(h, candidate)]
