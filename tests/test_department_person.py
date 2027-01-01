"""Department affiliation includes historical links, even through a different sign-in."""
from dataclasses import replace
from datetime import UTC, date, datetime

import pytest
from sqlalchemy import func, insert, select

from apps.api import models as m
from apps.api.auth import Actor, department_person
from apps.api.db import transaction
from apps.api.services import audit_log, contacts, people
from tests.conftest import grant_branding_editor


def _binding(identity, department):
    return m.RoleBinding(identity_id=identity, department_id=department, role='staff',
                         starts_on=date(2020, 1, 1), ends_on=date(2021, 1, 1), revoked=True)


def _session(identity, department):
    return m.Session(identity_id=identity, department_id=department, token_hash=m.uid(),
                     csrf_hash=m.uid(), expires_at=datetime(2021, 1, 1, tzinfo=UTC), revoked=True)


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_historical_department_links_across_people_and_actor_reads(h):
    grant_branding_editor(h)
    org, here = h.seed['organisation_id'], h.seed['department_id']
    actor = Actor(h.seed['identities']['admin'], here, org, 'Admin', frozenset({'admin'}), None, m.uid())
    local = ['History', 'Membership', 'Role', 'Session', 'Shared']
    hidden = ['Elsewhere', 'Foreign', 'Missing', 'Unbound']
    ids = {key: m.uid() for key in local + hidden}
    there = m.uid()
    with transaction(h.app.state.engine, write=True) as db:
        foreign = m.Organisation(name='Another organisation', timezone='UTC')
        db.add_all([foreign, m.Department(id=there, organisation_id=org, name='Sibling')])
        db.flush()
        db.add_all(m.Person(id=pid, organisation_id=foreign.id if key == 'Foreign' else org,
                            display_name='Example ' + key, active=key != 'History') for key, pid in ids.items())
        db.flush()
        db.add(m.DefinitionHistory(department_id=here, kind='people', object_id=ids['History'],
                                   object_revision=1, snapshot={}, actor_id=actor.identity_id, reason='Retired'))
        db.add(m.Membership(department_id=here, person_id=ids['Membership'], category_id=h.seed['category'],
                            starts_on=date(2020, 1, 1), ends_on=date(2021, 1, 1)))
        accounts = {key: m.uid() for key in ['Role', 'Session', 'Shared', 'Elsewhere', 'Foreign', 'Unbound', 'Other']}
        db.add_all(m.Identity(id=identity, issuer='test', subject=key, display_name='Account ' + key,
                              person_id=ids['Session' if key == 'Other' else key], disabled=True)
                   for key, identity in accounts.items())
        db.flush()
        db.add_all([_binding(accounts['Role'], here), _session(accounts['Session'], here),
                    _binding(accounts['Shared'], here), _session(accounts['Shared'], there),
                    _binding(accounts['Elsewhere'], there), _session(accounts['Elsewhere'], there),
                    _binding(accounts['Foreign'], here)])
        # Only the first actor's person has a link here, via a different identity.
        for key in ['Other', 'Elsewhere']:
            audit_log.record_event(db, replace(actor, identity_id=accounts[key]), 'policy.create', reason='Synthetic')

    path = '/api/search/references?collection=people&kind=people&q=Example'
    items = [{'kind': 'people', 'id': ids[key], 'label': 'Example ' + key} for key in local]
    assert h.get('coordinator', path) == {'items': items, 'has_more': False}
    assert h.get('coordinator', path + '&limit=2') == {'items': items[:2], 'has_more': True}
    h.get('staff', path, status=403)
    counts = {row['id']: row['people'] for row in h.get('admin', '/api/organisation')['departments']}
    assert counts == {here: len(h.seed['people']) + len(local) - 1, there: 2}

    with transaction(h.app.state.engine) as db:
        scoped = {ids[key] for key in local}
        assert contacts.contact_people(db, actor, set(ids.values())) == (scoped, scoped - {ids['Shared']})
        refs = people.visible_identity_references(db, actor, accounts.values())
        assert set(refs) == {accounts[key] for key in ['Role', 'Shared', 'Foreign']}
        assert refs[accounts['Foreign']] == {'display_name': 'Account Foreign', 'person_id': None}
        refs = people.visible_identity_references(db, actor, accounts.values(), include_unaffiliated=True)
        assert refs[accounts['Other']] == {'display_name': 'Example Session', 'person_id': ids['Session']}

    for events in (h.get('auditor', '/api/audit?action=policy')['events'],
                   h.get('auditor', '/api/audit?action=policy&fold=true')['events'],
                   h.get('auditor', '/api/home')['recent_changes']):
        names = {row['actor_id']: (row['actor_display_name'], row['actor_person_id']) for row in events}
        assert names[accounts['Other']] == ('Example Session', ids['Session'])
        assert names[accounts['Elsewhere']] == ('Account Elsewhere', None)


def _lookup_work(db, query, expected):
    raw = db.connection().connection.driver_connection
    steps = []
    raw.set_progress_handler(lambda: steps.append(1), 10)
    try:
        assert set(db.scalars(query)) == expected
    finally:
        raw.set_progress_handler(None, 0)
    return len(steps) * 10


def _assert_unrelated_roles_do_not_double_work(h, db, query, expected):
    before = _lookup_work(db, query, expected)
    db.add_all(_binding(h.seed['identities']['staff'], h.seed['department_id']) for _ in range(128))
    db.flush()
    after = _lookup_work(db, query, expected)
    assert 0 < after < 2 * before, (before, after)


@pytest.mark.parametrize('department_counts', [False, True])
def test_unrelated_role_history_does_not_multiply_people_lookup_work(h, department_counts):
    here, org = h.seed['department_id'], h.seed['organisation_id']
    with transaction(h.app.state.engine, write=True) as db:
        people = [m.uid() for _ in range(128)]
        db.execute(insert(m.Person), [{'id': pid, 'organisation_id': org, 'display_name': 'Example'} for pid in people])
        db.execute(insert(m.Identity), [{'issuer': 'test', 'subject': pid, 'person_id': pid,
                                        'display_name': 'Account'} for pid in people])
        if department_counts:
            # With statistics a correlated department can use the identity index.
            # Materialising the department's entire role set per person loses that advantage.
            query = select(select(func.count()).select_from(m.Person).where(
                department_person(org, m.Department.id)).scalar_subquery()).where(m.Department.id == here)
            expected = {len(h.seed['people'])}
            db.connection().exec_driver_sql('ANALYZE')
        else:
            query = select(m.Person.id).where(department_person(org, here))
            expected = set(h.seed['people'])
        # Hold the candidates fixed. Doubling the work would indicate that unrelated
        # department history is being revisited for each person without links.
        _assert_unrelated_roles_do_not_double_work(h, db, query, expected)


def test_point_lookup_via_role_ignores_unrelated_department_roles(h):
    here, org = h.seed['department_id'], h.seed['organisation_id']
    person, identity = m.uid(), m.uid()
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.Person(id=person, organisation_id=org, display_name='Example'))
        db.flush()
        db.add(m.Identity(id=identity, issuer='test', subject=identity, person_id=person, display_name='Account'))
        db.flush()
        db.add(_binding(identity, here))
        db.flush()
        query = select(m.Person.id).where(m.Person.id == person, department_person(org, here))
        _assert_unrelated_roles_do_not_double_work(h, db, query, {person})


def test_role_on_another_identity_avoids_sibling_session_history(h):
    here, org = h.seed['department_id'], h.seed['organisation_id']
    person, there = m.uid(), m.uid()
    with transaction(h.app.state.engine, write=True) as db:
        db.add_all([m.Department(id=there, organisation_id=org, name='Sibling'),
                    m.Person(id=person, organisation_id=org, display_name='Example')])
        db.flush()
        accounts = [m.uid() for _ in range(8)]
        db.add_all(m.Identity(id=identity, issuer='test', subject=identity, person_id=person,
                              display_name='Account', disabled=True) for identity in accounts)
        db.flush()
        db.add(_binding(accounts[-1], here))
        db.flush()
        query = select(m.Person.id).where(m.Person.id == person, department_person(org, here))
        before = _lookup_work(db, query, {person})
        db.add_all(_session(identity, there) for identity in accounts[:-1] for _ in range(32))
        db.flush()
        after = _lookup_work(db, query, {person})
        assert 0 < after < 2 * before, (before, after)
