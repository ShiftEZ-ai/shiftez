"""Creation Undo reads who created a row only from its own department's creation history, never from other kinds."""
from datetime import date

import pytest
from sqlalchemy import select
from apps.api import models as m
from apps.api.db import transaction
from .governance_support import identity
from .test_bulk import REASON, preview
from .test_bulk_creation_owned_tags import create_person
from .test_bulk_single_commands import undo as undo_command

DATABASES = ['h', pytest.param('pg', marks=pytest.mark.postgres)]


def other_department(db):
    org = m.Organisation(name='Another organisation', timezone='UTC')
    db.add(org)
    db.flush()
    other = m.Department(organisation_id=org.id, name='Another department')
    db.add(other)
    db.flush()
    return other.id


def plant(db, department_id, kind, object_id, actor_id):
    db.add(m.DefinitionHistory(department_id=department_id, kind=kind, object_id=object_id, object_revision=1,
                               snapshot={'id': object_id, 'revision': 1}, actor_id=actor_id,
                               reason='Synthetic colliding history'))


def seeded_with_foreign_creation(h, cls, planted_kind, creator, **fields):
    """A seeded row with no creation history at home, whose fixed id has revision-one history in another department."""
    with transaction(h.app.state.engine, write=True) as db:
        department = other_department(db)
        row = cls(department_id=h.seed['department_id'], **fields)
        db.add(row)
        db.flush()
        plant(db, department, planted_kind, row.id, h.seed['identities'][creator])
        return row.id, row.revision


@pytest.mark.parametrize('database', DATABASES)
@pytest.mark.parametrize('bulk', [False, True])
@pytest.mark.parametrize('planted_kind', ['services', 'categories'])
def test_catalogue_creation_undo_ignores_another_departments_history(request, database, bulk, planted_kind):
    h = request.getfixturevalue(database)
    ident, revision = seeded_with_foreign_creation(h, m.Service, planted_kind, 'admin',
                                                   name='Seeded clinic', starts_on=date(2020, 1, 1))
    if bulk:
        payload = {'item_kind': 'catalogue.undo_create', 'common': {'catalogue': 'services'},
                   'items': [{'target_id': ident, 'expected_revision': revision, 'payload': {}}], 'reason': REASON}
        checked = preview(h, 'admin', payload)
        assert [issue['code'] for issue in checked['items'][0]['issues']] == ['FORBIDDEN']
        assert h.command('admin', 'bulk.apply', payload, status=409)['error']['code'] == 'FORBIDDEN'
    else:
        refused = h.command('admin', 'catalogue.undo_create', {'catalogue': 'services', 'reason': REASON},
                            ident, revision, status=403)
        assert refused['error']['code'] == 'FORBIDDEN'
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Service, ident).revision == revision


@pytest.mark.parametrize('database', DATABASES)
@pytest.mark.parametrize('bulk', [False, True])
@pytest.mark.parametrize('planted_kind', ['membership.create', 'services'])
def test_membership_creation_undo_ignores_another_departments_history(request, database, bulk, planted_kind):
    h = request.getfixturevalue(database)
    category = h.configure('categories', {'name': 'Seeded group', 'starts_on': '2020-01-01'})['record']
    ident, revision = seeded_with_foreign_creation(h, m.Membership, planted_kind, 'coordinator',
        person_id=h.seed['people'][0], category_id=category['id'], starts_on=date(2026, 10, 1))
    items = {'items': [{'id': ident, 'revision': revision}]}
    if bulk:
        payload = {'item_kind': 'membership.undo_create', 'items': [{'payload': items}], 'reason': REASON}
        assert h.command('coordinator', 'bulk.apply', payload, status=403)['error']['code'] == 'FORBIDDEN'
    else:
        h.command('coordinator', 'membership.undo_create', {**items, 'reason': REASON}, status=403)
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Membership, ident).revision == revision


@pytest.mark.parametrize('database', DATABASES)
def test_eligibility_creation_undo_keeps_a_row_created_only_in_another_department(request, database):
    """Eligibility Undo has no up-front creator check; the batch creator read alone must keep the row."""
    h = request.getfixturevalue(database)
    service = h.configure('services', {'name': 'Seeded permission clinic', 'starts_on': '2020-01-01'})['record']
    ident, revision = seeded_with_foreign_creation(h, m.Eligibility, 'eligibility.create', 'credentialer',
        person_id=h.seed['people'][0], service_id=service['id'], starts_on=date(2026, 10, 1))
    reply = h.command('credentialer', 'eligibility.undo_create',
                      {'items': [{'id': ident, 'revision': revision}], 'reason': REASON})
    assert (reply['removed'], reply['kept']) == (0, 1)
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Eligibility, ident).revision == revision


@pytest.mark.parametrize('database', DATABASES)
@pytest.mark.parametrize('seeded', [True, False])
def test_staffing_proposal_history_never_makes_its_proposer_a_creator(request, database, seeded):
    """A same-department staffing proposal writes revision-one history on a duty type without creating it."""
    h = request.getfixturevalue(database)
    proposer = identity(h, 'proposer', ['admin'])
    if seeded:
        with transaction(h.app.state.engine, write=True) as db:
            row = m.AssignmentType(department_id=h.seed['department_id'], name='Seeded duty',
                                   starts_on=date(2020, 1, 1), definition={})
            db.add(row)
            db.flush()
            duty = {'id': row.id, 'revision': row.revision}
    else:
        duty = h.configure('assignment_types', {'name': 'Created duty', 'starts_on': '2020-01-01',
                                                'definition': {}})['record']
    with transaction(h.app.state.engine, write=True) as db:
        plant(db, h.seed['department_id'], 'duty_staffing_proposal', duty['id'], proposer)
    undo = {'catalogue': 'assignment_types', 'reason': REASON}
    refused = h.command('proposer', 'catalogue.undo_create', undo, duty['id'], duty['revision'], status=403)
    assert refused['error']['code'] == 'FORBIDDEN'
    if seeded:
        with transaction(h.app.state.engine) as db:
            assert db.get(m.AssignmentType, duty['id']).revision == duty['revision']
    else:
        h.command('admin', 'catalogue.undo_create', undo, duty['id'], duty['revision'])
        with transaction(h.app.state.engine) as db:
            assert db.get(m.AssignmentType, duty['id']) is None


@pytest.mark.parametrize('database', DATABASES)
def test_person_creation_undo_reads_tag_provenance_only_from_its_department_and_kinds(request, database):
    h = request.getfixturevalue(database)
    person, undo = create_person(h, False)
    with transaction(h.app.state.engine, write=True) as db:
        member_id = db.scalar(select(m.TagMember.id).where(m.TagMember.member_id == person['id']))
        department = other_department(db)
        admin = h.seed['identities']['admin']
        plant(db, department, 'tag.member_add', member_id, admin)
        plant(db, department, 'people', person['id'], admin)
        plant(db, h.seed['department_id'], 'duty_staffing_proposal', person['id'], admin)
    undo_command(h, 'coordinator', undo)
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Person, person['id']) is None
        assert db.get(m.TagMember, member_id) is None
