"""Two organisations on one deployment: nothing of one reaches the other, and probing it changes nothing.

The fixture keeps the seeded organisation, adds a second department inside it through the department command, and
adds a second organisation with its own department, people, sign-ins and catalogue. On PostgreSQL the API runs as
the production-shaped non-owner role from infra/database-roles.sql; setup and the side-effect digest use the owner.
"""
from datetime import date, timedelta
import hashlib
import json
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api import models as m
from apps.api.auth import PASSWORDS
from apps.api.db import transaction
from apps.api.services.contacts import seed as seed_contacts
from apps.api.services.event_defaults import seed_department
from apps.api.services.leave_types import seed as seed_leave_types
from apps.api.services.scoring_defaults import seed as seed_scoring_defaults
from apps.api.settings import new_department_session_limits
from packages.contracts.schemas import INSTALLATION_ADMIN_ROLE, TypeDefinition
from .clock_support import freeze_clock
from .conftest import TEST_PASSWORD
from .test_department_create import name_test_administrators, payload, token
from .test_postgres_roles import runtime  # noqa: F401 (the production-shaped role harness)
from .unit_seed import SqliteScenarioPool, restore_scenario

pytestmark = [pytest.mark.integration, pytest.mark.invariant(guards=(
    "tests/conftest.py", "requirements/", "pyproject.toml",
    "migrations/", "alembic.ini", "apps/api/db.py", "apps/api/models.py", "apps/api/schema.py",
    "packages/contracts/tenancy.py", "apps/api/auth.py", "apps/api/services/test_classification.py",
    "apps/api/services/access.py", "tests/test_postgres_roles.py",
))]

# What these checks do not cover yet; each line leaves when a check for it lands.
KNOWN_GAPS = (
    "Isolation rests on query filters alone: published-rota row policies (0170) stay inert until activation, and "
    "other tables have none (test_organisation_row_security.py).",
    "An identity bound in both organisations, live streams beyond one pulse, push, email and imports other than leave are not probed.",
)
ROLES = ("admin", "coordinator", "approver", "staff", "auditor", "operator")
OTHER = "b_"  # sign-in prefix of the second organisation
EXPIRING_CREDENTIALS_PATH = "/api/home/expiring-credentials"
READS = ("/api/me", "/api/home", EXPIRING_CREDENTIALS_PATH, "/api/workspaces", "/api/jobs", "/api/directory",
         "/api/content", "/api/requests", "/api/requests/all", "/api/access", "/api/audit", "/api/notifications",
         "/api/calendar", "/api/publications",
         "/api/swaps", "/api/wishes", "/api/availability?start=2026-10-01&end=2026-11-01", "/api/catalogues", "/api/policies", "/api/rotation-board",
         "/api/schedule/sessions", "/api/events?once=true")
EFFECTIVE = {"starts_on": date(2020, 1, 1), "active": True}


def _preauth_roles(harness):
    """Seed reusable read-only sessions once for the isolation scenario pool."""
    for role in ROLES:
        harness.client(role)


@pytest.fixture(scope="module")
def _organisation_sqlite_pool(tmp_path_factory, database_template):
    template_path, seed = database_template
    pool = SqliteScenarioPool(
        tmp_path_factory.mktemp("organisation-isolation"),
        template_path,
        seed,
        base_setup=_preauth_roles,
    )
    try:
        yield pool
    finally:
        pool.close()


@pytest.fixture
def h(request):
    """Reuse the seeded SQLite app and sessions while restoring a pristine database per test."""
    if getattr(request, "param", "sqlite") == "postgresql":
        yield request.getfixturevalue("pg")
        return
    yield request.getfixturevalue("_organisation_sqlite_pool").prepare_test()


def second_organisation(db, password_hash):
    """A second tenant shaped like the seeded one (scripts/manage.py demo_data), with prefixed sign-ins."""
    organisation = m.Organisation(name="Second synthetic organisation", timezone="UTC", week_start=1)
    db.add(organisation); db.flush()
    department = m.Department(organisation_id=organisation.id, name="Second organisation department (test)",
                              **new_department_session_limits())
    db.add(department); db.flush()
    seed_department(db, department)
    seed_leave_types(db, department.id)
    seed_contacts(db, department.id)
    people = [m.Person(organisation_id=organisation.id, display_name=f"Fictional member B{n}") for n in (1, 2)]
    db.add_all(people); db.flush()
    identities = {}
    for role in ROLES[:5]:
        row = m.Identity(issuer="local-development", subject=OTHER + role, display_name=f"Fictional {OTHER}{role}",
                         password_hash=password_hash, person_id=people[0].id if role == "staff" else None)
        db.add(row); db.flush(); identities[OTHER + role] = row.id
        db.add(m.RoleBinding(identity_id=row.id, department_id=department.id, role=role, starts_on=date(2020, 1, 1)))
    seed_scoring_defaults(db, department.id)
    effective = {"department_id": department.id, **EFFECTIVE}
    location_type = m.LocationType(name="Second organisation room type", description="Synthetic", **effective)
    service = m.Service(name="Second organisation clinic", description="Synthetic", **effective)
    typ = m.AssignmentType(name="Second organisation session", description="Synthetic",
                           definition=TypeDefinition(maximum_duration_minutes=960).model_dump(mode="json"),
                           **effective)
    db.add_all([location_type, service, typ]); db.flush()
    location = m.Location(name="Second organisation room", location_type_id=location_type.id, capacity=2, **effective)
    db.add(location); db.flush()
    return {"organisation_id": organisation.id, "department_id": department.id, "people": [p.id for p in people],
            "identities": identities, "service": service.id, "location": location.id, "type": typ.id}


def digest(engine, organisation_id, department_ids):
    """Every row the organisation owns directly or through its departments, as one hash per table."""
    out = {}
    with engine.connect() as db:
        for name, table in sorted(m.Base.metadata.tables.items()):
            columns = table.columns
            if "department_id" in columns:
                where = columns.department_id.in_(department_ids)
                if columns.department_id.nullable and "organisation_id" in columns:
                    # Include organisation defaults as well as department overrides.
                    where |= columns.department_id.is_(None) & (columns.organisation_id == organisation_id)
            elif "organisation_id" in columns:
                where = columns.organisation_id == organisation_id
            elif name == "organisations":
                where = columns.id == organisation_id
            else:
                continue
            rows = db.execute(select(table).where(where).order_by(*table.primary_key.columns)).all()
            out[name] = hashlib.sha256(repr(rows).encode()).hexdigest()
    return out


def body(response):
    return response.text if response.headers.get("content-type", "").startswith(("application/json", "text/")) else ""


def leaks(h, roles, markers, paths=READS):
    """Each response that carries one of the other organisation's ids or texts, as (role, path, marker)."""
    found = []
    for role in roles:
        client = h.client(role)
        for path in paths:
            text = body(client.get(path))
            found += [(role, path, marker) for marker in markers if marker in text]
    return found


def create_sibling_department(h):
    name_test_administrators(h)
    value = payload(h, name="Second department (test)", reason="A sibling department inside the seeded organisation")
    return h.command("operator", "department.create", value, expected_fingerprint=token(h, value))["department"]


@pytest.fixture(params=["sqlite", pytest.param("postgres", marks=pytest.mark.postgres)])
def tenants(request):
    if request.param == "sqlite":
        h = request.getfixturevalue("h")
        def build_two_tenants(template):
            owner = template.app.state.engine
            with transaction(owner, write=True) as db:
                password_hash = PASSWORDS.hash(TEST_PASSWORD)
                other = second_organisation(db, password_hash)
            return other, create_sibling_department(template)

        other, sibling = restore_scenario(h, "two-organisations", build_two_tenants)
        owner = h.app.state.engine
    else:
        h = request.getfixturevalue("runtime")
        owner = request.getfixturevalue("pg").app.state.engine
        with transaction(owner, write=True) as db:
            password_hash = PASSWORDS.hash(TEST_PASSWORD)
            other = second_organisation(db, password_hash)
        sibling = create_sibling_department(h)
    h.seed["identities"].update(other["identities"])
    return h, owner, other, sibling


def test_removed_input_requires_an_authorised_person_even_on_a_later_page(tenants, monkeypatch):
    h, owner, other, sibling = tenants
    workspace = h.shift(h.workspace(), people=[])['workspace']
    frozen = h.snapshot(workspace)
    with transaction(owner, write=True) as db:
        local, adjacent = [m.Person(organisation_id=h.seed['organisation_id'], display_name=label)
                           for label in ('Retired local attribution', 'Outside this department')]
        db.add_all([local, adjacent])
        db.flush()
        for row, department in ((local, h.seed['department_id']), (adjacent, sibling['id'])):
            db.add(m.DefinitionHistory(department_id=department, kind='people', object_id=row.id,
                   object_revision=1, actor_id=h.seed['identities']['admin'], snapshot={}, reason='Synthetic history'))
        job = m.Job(department_id=h.seed['department_id'], workspace_id=workspace['id'],
                    requested_by=h.seed['identities']['coordinator'], kind='generation', status='succeeded',
                    input_fingerprint=frozen['fingerprint'], input_snapshot=frozen)
        db.add(job)
        db.flush()
        job_id, local_id = job.id, local.id
        outside = [adjacent.id, other['people'][0]]
    path = f'/api/jobs/{job_id}/input-changes'
    manifest = frozen['input_manifest']

    def retain(person, fact_person):
        ref = {'kind': 'wishes', 'id': 'removed', 'hash': 'original', 'person_id': person,
               'facts': {'person_id': fact_person, 'detail': 'retained marker'}}
        saved = {**manifest, 'sources': {**manifest['sources'], 'wishes:removed': ref}}
        with transaction(owner, write=True) as db:
            db.execute(m.Job.__table__.update().where(m.Job.id == job_id).values(
                input_snapshot={**frozen, 'input_manifest': saved}))

    for ident in outside:
        for person, fact_person in ((ident, ident), (ident, local_id), (local_id, ident)):
            retain(person, fact_person)
            for suffix in ('', '?offset=100&limit=1'):
                reply = h.get('coordinator', path + suffix, status=409)
                assert reply['error']['code'] == 'INPUT_COMPARISON_UNAVAILABLE' and 'changes' not in reply
                assert all(marker not in json.dumps(reply) for marker in (
                    ident, 'Outside this department', 'Fictional member B1', 'retained marker'))
    retain(local_id, local_id)
    removed = next(row for row in h.get('coordinator', path)['changes'] if row['id'] == 'removed')
    assert removed['change'] == 'removed' and removed['person_name'] == 'Retired local attribution'

    from apps.api import main
    snapshot = main.domain_snapshot

    def source(kind, ident, **facts):
        return {'kind': kind, 'id': ident, 'hash': 'synthetic', 'facts': facts,
                **({'person_id': facts['person_id']} if 'person_id' in facts else {})}

    def inject(data, rows):
        original = data['input_manifest']
        extra = {r['kind'] + ':' + r['id']: r for r in rows}
        return {**data, 'input_manifest': {**original, 'sources': {**original['sources'], **extra}}}

    def compare(side, rows, status, offset=1):
        with transaction(owner, write=True) as db:
            db.execute(m.Job.__table__.update().where(m.Job.id == job_id).values(
                input_snapshot=inject(frozen, rows) if side == 'before' else frozen))
        with monkeypatch.context() as patch:
            if side == 'after':
                patch.setattr(main, 'domain_snapshot', lambda *a, **kw: inject(snapshot(*a, **kw), rows))
            return h.get('coordinator', path + f'?offset={offset}&limit=1', status=status)

    prior = source('mentorships', 'a', person_id=local_id, mentor_id=h.seed['people'][0])
    later = source('rotations', 'z', person_id=local_id, mentor_id=h.seed['people'][1])
    for side in ('before', 'after'):
        page = compare(side, [prior, later], 200)
        assert page['total'] == 2 and page['offset'] == 1 and not page['has_more']
        [item] = page['changes']
        assert item['id'] == 'z' and item[side] == later['facts']
        assert item['person_name'] == 'Retired local attribution'
        partner = h.seed['people'][0]
        goal = {'people': {local_id: {'value': 3, 'available': 5}}, 'pairs': {local_id: {partner: 1}}}
        history = source('fairness_history', 'a', goal=goal)
        cover = source('policies', 'b', definition={'rule': {'kind': 'minimum_cover', 'minimum': 1,
                                                           'when_person_ids': [local_id, partner]}})
        target = source('policies', 'c', definition={'rule': {'kind': 'balance_goal', 'metric': 'duties',
                        'aim': 'target', 'person_amounts': {local_id: 3}}})
        for offset, row in enumerate((history, cover, target)):
            [item] = compare(side, [history, cover, target], 200, offset)['changes']
            assert item[side] == row['facts']
        for ident in outside:
            for damaged in (
                source('policies', 'a', definition={'rule': {'kind': 'balance_goal', 'metric': 'duties',
                                                            'aim': 'target', 'person_amounts': {ident: 3}}}),
                source('rule_lines', 'a', settings={'balance_goal': {'person_amounts': {ident: 3}}}),
                source('policies', 'a', definition={'rule': {'person_amounts': [ident]}}),
                source('policies', 'a', definition={'rule': {'kind': 'minimum_cover', 'minimum': 1,
                                                           'when_person_ids': [ident]}}),
                source('fairness_history', 'a', goal={'people': {ident: {'value': 3, 'available': 5}}}),
                source('fairness_history', 'a', goal={'pairs': {ident: {local_id: 1}}}),
                source('fairness_history', 'a', goal={'pairs': {local_id: {ident: 1}}}),
                source('fairness_history', 'a', goal={'distribution': [{'person_id': local_id, 'partner_id': ident}]}),
                source('mentorships', 'a', person_id=local_id, mentor_id=ident),
                source('rotations', 'a', person_id=local_id, mentor_id=ident),
                source('people', local_id, id=ident),
                {**source('people', local_id, id=local_id), 'source_id': ident},
                source('people', ident, id=ident),
                source('shifts', 'a', participants=[{'person_id': ident}]),
                source('shifts', 'a', participants=[{'person_id': local_id, 'supervisor_person_id': ident}]),
                source('tags', 'a', members={'people': [ident]}),
                source('applied_planning_population', 'a', value=[ident]),
                source('policies', 'a', template_line={'person_id': ident}),
                source('policies', 'a', definition={'scope': {'field': 'person_ids', 'values': [ident]}}),
                source('recurring_series', 'a', definition={'default_person_ids': [ident]}),
                {**source('memberships', 'a', person_id=local_id), 'person_id': ident},
                {**source('memberships', 'a', person_id=ident), 'person_id': local_id},
            ):
                for offset in (0, 1):
                    error = compare(side, [damaged, later], 409, offset)
                    assert error['error']['code'] == 'INPUT_COMPARISON_UNAVAILABLE'
                    assert ident not in json.dumps(error) and 'changes' not in error
        # Local scope alone cannot prove that two copies identify the same person.
        for damaged in (source('people', local_id, id=h.seed['people'][0]),
                        {**source('wishes', 'a', person_id=local_id), 'person_id': h.seed['people'][0]}):
            assert compare(side, [damaged, later], 409)['error']['code'] == 'INPUT_COMPARISON_UNAVAILABLE'


def test_person_classification_requires_matching_scope_even_after_preload_and_rollback(tenants):
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError, IntegrityError
    from apps.api.db import OrganisationContextError, bind_organisation
    from apps.api.services.test_classification import (classified_ids, is_test_identity, preload, write_classification)

    h, owner, other, _ = tenants
    here, there = h.seed["organisation_id"], other["organisation_id"]
    own, foreign = h.seed["people"][0], other["people"][0]
    with transaction(owner, write=True) as db:
        local = db.get(m.Person, own)
        # Missing transaction tenant context must fail closed for all person classification helpers.
        with pytest.raises(OrganisationContextError):
            classified_ids(db, m.Person, [own], organisation_id=here)
        with pytest.raises(OrganisationContextError):
            preload(db, m.Person, [own], organisation_id=here)
        with pytest.raises(OrganisationContextError):
            is_test_identity(local, db, organisation_id=here)
        with pytest.raises(OrganisationContextError):
            write_classification(db, local, False, previous=True, organisation_id=here)
    with transaction(owner, write=True) as db:
        bind_organisation(db, there)
        row = db.get(m.Person, foreign)
        assert write_classification(db, row, True, organisation_id=there) is False
        assert is_test_identity(row, db, organisation_id=there)
    with transaction(owner, write=True) as db:
        bind_organisation(db, here)
        local, remote = db.get(m.Person, own), db.get(m.Person, foreign)
        preload(db, m.Person, [own, foreign], organisation_id=here)
        assert classified_ids(db, m.Person, [own, foreign], organisation_id=here) == {own}
        assert is_test_identity(local, db, organisation_id=here)
        for scope in (None, there):
            with pytest.raises(OrganisationContextError):
                classified_ids(db, m.Person, [foreign], organisation_id=scope)
            with pytest.raises(OrganisationContextError):
                preload(db, m.Person, [foreign], organisation_id=scope)
        for scope in (None, here, there):
            with pytest.raises(OrganisationContextError):
                is_test_identity(remote, db, organisation_id=scope)
            with pytest.raises(OrganisationContextError):
                write_classification(db, remote, False, previous=True, organisation_id=scope)
        with pytest.raises(IntegrityError), db.begin_nested():
            db.add(m.PersonTestClassification(person_id=other["people"][1], organisation_id=here))
            db.flush()
        savepoint = db.begin_nested()
        assert write_classification(db, local, False, organisation_id=here) is True
        assert not is_test_identity(local, db, organisation_id=here)
        savepoint.rollback()
        assert is_test_identity(local, db, organisation_id=here)
    if owner.dialect.name == "postgresql":
        # On PostgreSQL, the production-shaped non-owner role enforces RLS on person_test_classifications.
        runtime_engine = h.app.state.engine
        with transaction(runtime_engine) as db:
            assert db.scalar(text("SELECT count(*) FROM person_test_classifications")) == 0
            with pytest.raises(DBAPIError) as error, db.begin_nested():
                db.execute(text("INSERT INTO person_test_classifications (organisation_id, person_id) VALUES (:org, :pid)"),
                           {"org": here, "pid": h.seed["people"][1]})
            assert error.value.orig.sqlstate == "42501"
            assert db.execute(text("DELETE FROM person_test_classifications WHERE person_id = :pid"),
                              {"pid": own}).rowcount == 0
        with transaction(runtime_engine) as db:
            bind_organisation(db, there)
            assert set(db.scalars(text("SELECT person_id FROM person_test_classifications"))) == {foreign}
            with pytest.raises(DBAPIError) as error, db.begin_nested():
                db.execute(text("INSERT INTO person_test_classifications (organisation_id, person_id) VALUES (:org, :pid)"),
                           {"org": here, "pid": h.seed["people"][1]})
            assert error.value.orig.sqlstate == "42501"
            assert db.execute(text("DELETE FROM person_test_classifications WHERE person_id = :pid"),
                              {"pid": own}).rowcount == 0
        with transaction(runtime_engine) as db:
            bind_organisation(db, here)
            visible = set(db.scalars(text("SELECT person_id FROM person_test_classifications")))
            assert own in visible and foreign not in visible
            savepoint = db.begin_nested()
            assert db.execute(text("DELETE FROM person_test_classifications WHERE person_id = :pid"),
                              {"pid": own}).rowcount == 1
            savepoint.rollback()
    payload = {"catalogue": "people", "value": {"display_name": "Synthetic probe", "is_test": False},
               "reason": "Synthetic classification probe"}
    h.command("admin", "catalogue.update", payload, foreign, 1, status=404)
    assert foreign not in {p["id"] for p in h.get("admin", "/api/catalogues?include=people")["people"]}
    with transaction(owner) as db:
        bind_organisation(db, there)
        assert classified_ids(db, m.Person, [own, foreign], organisation_id=there) == {foreign}
        assert not db.scalar(select(m.DefinitionHistory.id).where(m.DefinitionHistory.object_id == foreign))


def test_organisation_settings_require_a_grant_in_the_active_organisation(tenants):
    h, owner, other, _ = tenants
    with transaction(owner, write=True) as db:
        # A synthetic identity with access in both tenants exercises the scope of the installation role.
        db.add(m.RoleBinding(identity_id=h.seed['identities']['admin'], department_id=other['department_id'],
                             role=INSTALLATION_ADMIN_ROLE, starts_on=EFFECTIVE['starts_on']))
    me = h.get('admin', '/api/me')
    organisation, department = me['organisation'], me['department']
    # The grant counts in the organisation that gave it, and nowhere else: not here, not to pass it on here.
    assert INSTALLATION_ADMIN_ROLE not in me['roles']
    assert me['can_edit_organisation_settings'] is False
    passed_on = h.command('admin', 'role.grant', {'identity_id': h.seed['identities']['coordinator'], 'role': INSTALLATION_ADMIN_ROLE,
        'starts_on': EFFECTIVE['starts_on'].isoformat(), 'reason': 'A grant of another organisation'}, status=403)
    assert passed_on['error']['code'] == 'FORBIDDEN'
    payload = {'department_name': department['name'], 'department_revision': department['revision'],
        'organisation_name': 'Renamed test organisation', 'timezone': organisation['timezone'],
        'week_start': organisation['week_start'], 'reason': 'Exercise the scope of organisation settings'}
    denied = h.command('admin', 'department.settings', payload, department['id'], organisation['revision'], status=403)
    assert denied['error']['code'] == 'ORGANISATION_ADMIN_REQUIRED'
    assert h.get('admin', '/api/me')['organisation'] == organisation


def test_another_organisations_grant_cannot_replace_the_last_scoped_holder(tenants):
    h, owner, other, _ = tenants
    with transaction(owner, write=True) as db:
        db.add(m.RoleBinding(identity_id=other['identities'][OTHER + 'admin'], department_id=other['department_id'],
                             role=INSTALLATION_ADMIN_ROLE, starts_on=EFFECTIVE['starts_on']))
    reason = {'reason': 'Exercise the last organisation settings holder guard'}
    grant = h.command('operator', 'role.grant', {'identity_id': h.seed['identities']['admin'],
        'role': INSTALLATION_ADMIN_ROLE, 'starts_on': EFFECTIVE['starts_on'].isoformat(), **reason})['record']
    denied = h.command('operator', 'role.revoke', reason, grant['id'], grant['revision'], status=409)
    assert denied['error']['code'] == 'LAST_INSTALLATION_ADMIN'
    assert h.get('admin', '/api/me')['can_edit_organisation_settings'] is True


def test_anonymising_a_leaver_keeps_another_organisations_last_holder(tenants):
    h, owner, other, _ = tenants
    person_id = h.seed['people'][0]  # linked to the synthetic staff sign-in
    staff = h.seed['identities']['staff']
    grant = {'role': INSTALLATION_ADMIN_ROLE, 'starts_on': EFFECTIVE['starts_on'].isoformat(),
             'reason': 'Synthetic installation grant'}
    for identity_id in (staff, h.seed['identities']['admin']):
        h.command('operator', 'role.grant', {**grant, 'identity_id': identity_id})
    with transaction(owner, write=True) as db:
        # The same synthetic sign-in is the second organisation's only holder.
        db.add(m.RoleBinding(identity_id=staff, department_id=other['department_id'],
                             role=INSTALLATION_ADMIN_ROLE, starts_on=EFFECTIVE['starts_on']))
    person = next(p for p in h.get('admin', '/api/catalogues')['people'] if p['id'] == person_id)
    person = h.configure('people', {'display_name': person['display_name'], 'active': False},
                         person_id, person['revision'])['record']
    refused = h.command('admin', 'person.anonymise', {'reason': 'Remove synthetic leaver details'},
                        person_id, person['revision'], status=409)
    assert refused['error']['code'] == 'LAST_INSTALLATION_ADMIN'
    with transaction(owner) as db:
        assert not db.get(m.Identity, staff).disabled


def test_home_expiring_credentials_is_bounded_and_department_scoped(tenants, monkeypatch):
    h, owner, other, sibling = tenants
    now = freeze_clock(monkeypatch)
    dept, people = h.seed['department_id'], h.seed['people']
    clinic, skill = h.seed['services'][0], h.seed['capability']
    with transaction(owner, write=True) as db:
        org = db.get(m.Organisation, h.seed['organisation_id'])
        today = now.astimezone(ZoneInfo(org.timezone)).date()
        dates = {'starts_on': today - timedelta(days=5), 'department_id': dept}
        for n in range(1, 7):
            db.add(m.Eligibility(**dates, person_id=people[0], service_id=clinic, ends_on=today + timedelta(days=n)))
        db.add(m.Eligibility(**dates, person_id=people[1], service_id=clinic, ends_on=today + timedelta(days=1)))
        db.add(m.Eligibility(**dates, person_id=people[2], service_id=clinic, ends_on=today + timedelta(days=1),
                             withdrawn=True))
        for n, revoked in ((0, False), (2, False), (3, True), (31, False), (32, False)):
            db.add(m.CapabilityGrant(**dates, person_id=people[0], capability_id=skill,
                                     granted_by=h.seed['identities']['credentialer'], evidence='Synthetic evidence',
                                     ends_on=today + timedelta(days=n), revoked=revoked))
        other_org = db.get(m.Organisation, other['organisation_id'])
        other_today = now.astimezone(ZoneInfo(other_org.timezone)).date()
        db.add(m.Eligibility(department_id=other['department_id'], person_id=other['people'][0],
                             service_id=other['service'], starts_on=other_today - timedelta(days=1),
                             ends_on=other_today + timedelta(days=1)))
    path = EXPIRING_CREDENTIALS_PATH
    h.get('staff', path, status=403)
    h.get('coordinator', path, status=403)
    result = h.get('credentialer', path)
    assert h.get('admin', path) == result
    assert result['count'] == 9
    assert result['groups'] == [
        {'kind': kind, 'item_id': item_id, 'last_day': (today + timedelta(days=n)).isoformat(),
         'count': count, 'person_id': person_id}
        for kind, item_id, n, count, person_id in (
            ('clinic', clinic, 0, 2, None),
            ('clinic', clinic, 1, 1, people[0]),
            ('skill', skill, 1, 1, people[0]),
            ('clinic', clinic, 2, 1, people[0]),
            ('clinic', clinic, 3, 1, people[0]),
            ('clinic', clinic, 4, 1, people[0]),
        )
    ]
    assert h.get(OTHER + 'admin', path) == {'count': 1, 'groups': [
        {'kind': 'clinic', 'item_id': other['service'], 'last_day': other_today.isoformat(),
         'count': 1, 'person_id': other['people'][0]},
    ]}
    with TestClient(h.app, base_url=h.settings.public_origin) as sibling_admin:
        login = sibling_admin.post('/auth/login', headers={'origin': h.settings.public_origin},
                                   json={'username': 'admin', 'password': TEST_PASSWORD, 'department_id': sibling['id']})
        assert login.status_code == 200, login.text
        response = sibling_admin.get(path)
        assert response.status_code == 200, response.text
        assert response.json() == {'count': 0, 'groups': []}


def content(h, prefix, service, location, typ, person, marker):
    """A private draft with a shift, a leave request, an announcement, a calendar feed and a finished job."""
    w = h.command(prefix + "coordinator", "workspace.create", {"name": marker + " draft", "starts_on": "2026-10-04",
                                                                "ends_on": "2026-10-11"})["workspace"]
    w = h.command(prefix + "coordinator", "shift.create", {
        "workspace_id": w["id"], "assignment_type_id": typ, "location_id": location, "service_ids": [service],
        "start": "2026-10-05T08:00:00+00:00", "end": "2026-10-05T12:00:00+00:00", "attributes": {},
        "participants": [{"person_id": person, "start": "2026-10-05T08:00:00+00:00",
                          "end": "2026-10-05T12:00:00+00:00"}],
        "override_reason": "Synthetic assignment"}, revision=w["revision"])["workspace"]
    request = h.command(prefix + "staff", "request.create", {
        "person_id": person, "kind": "leave", "start": "2026-10-06T00:00:00+00:00", "end": "2026-10-06T23:59:00+00:00",
        "private_reason": marker + " reason"})["record"]
    notice = h.configure("department_content", {"name": marker + " notice", "description": marker + " text",
                                                "starts_on": "2020-01-01", "audience": {"roles": ["staff"]},
                                                "notify": False}, role=prefix + "coordinator")["record"]
    feed = h.command(prefix + "staff", "calendar_feed.create", {})["path"]
    detail = h.get(prefix + "coordinator", "/api/workspaces/" + w["id"])
    w, shift = detail["workspace"], detail["shifts"][0]["id"]
    job = h.command(prefix + "coordinator", "job.create", {"workspace_id": w["id"], "kind": "generation"},
                    revision=w["revision"])["job"]
    h.process_jobs()
    return {"workspace": w["id"], "shift": shift, "request": request["id"], "notice": notice["id"], "feed": feed,
            "job": job["id"]}


def test_staffing_proposal_access_is_department_scoped(tenants):
    from .test_duty_staffing_approval import PENDING, decide, duty_type, edit, save

    h, _, _, _ = tenants
    duty = duty_type(h)
    proposal = save(h, duty, edit(duty))['staffing_proposal']
    assert h.get(OTHER + 'approver', PENDING)['proposals'] == []
    assert h.get(OTHER + 'admin', f"{PENDING}?duty_type_id={duty['id']}", status=404)['error']['code'] == 'NOT_FOUND'
    assert decide(h, proposal, OTHER + 'approver', status=404)['error']['code'] == 'NOT_FOUND'
    assert save(h, duty, edit(duty), kind='rule.propose', role=OTHER + 'admin', status=404)['error']['code'] == 'NOT_FOUND'
    assert h.get('staff', PENDING, status=403)['error']['code'] == 'FORBIDDEN'
    assert h.get('approver', PENDING)['proposals'][0]['proposal'] == proposal


def test_contract_dates_and_compensation_reports_are_department_scoped(tenants):
    from .test_mandatory_compensation import contract, date_set, duty

    h, _, _, _ = tenants
    dates = date_set(h)
    value = duty(mandatory_compensation=contract(dates, 13250))
    denied = h.configure('assignment_types', value, role=OTHER + 'admin', status=404)
    assert denied['error']['code'] == 'NOT_FOUND'
    typ = h.configure('assignment_types', value)['record']
    issued = h.publish(h.shift(h.workspace(), typ=typ['id'])['workspace'])
    url = '/api/reports/' + issued['publication_id'] + '?format=compensation'
    assert h.get('coordinator', url)['rows'][0]['overtime_rate_bps'] == 13250
    assert h.get(OTHER + 'coordinator', url, status=404)['error']['code'] == 'NOT_FOUND'


def test_service_free_overtime_observations_stay_in_their_department(tenants):
    from apps.api.services.overtime_availability import overtime_observations

    h, owner, other, sibling = tenants
    with transaction(owner, write=True) as db:
        typ = db.get(m.AssignmentType, h.seed["type"])
        typ.definition = {**typ.definition, "purpose": "group"}
    draft = h.workspace()
    h.command("coordinator", "shift.create", {"workspace_id": draft["id"], "assignment_type_id": h.seed["type"],
              "location_id": h.seed["locations"][0], "service_ids": [], "start": "2026-10-05T08:00:00+02:00",
              "end": "2026-10-05T12:00:00+02:00", "participants": []}, revision=draft["revision"])
    # No service identifier can distinguish the tenants for this duty.
    with transaction(h.app.state.engine) as db:
        def observed(department, workspace_id=None):
            return overtime_observations(db, department, {"organisation": {"timezone": "UTC"}, "services": {}},
                                         date(2026, 10, 5), date(2026, 10, 6), workspace_id=workspace_id)

        assert observed(h.seed["department_id"]) == [["2026-10-05", []]]
        assert observed(sibling["id"]) == observed(other["department_id"]) == []
        assert observed(sibling["id"], draft["id"]) == observed(other["department_id"], draft["id"]) == []


def test_overtime_context_date_sets_stay_in_their_department(tenants):
    from apps.api.auth import authenticate
    from apps.api.services.overtime_availability import _context

    h, owner, other, sibling = tenants
    own_set = h.configure("date_sets", {
        "name": "Own synthetic date set",
        "entries": [{"name": "Own day", "first_day": "2026-10-05", "last_day": "2026-10-05"}],
    })["record"]
    other_set = h.command(OTHER + "admin", "catalogue.create", {
        "catalogue": "date_sets",
        "value": {"name": "Other org synthetic date set",
                  "entries": [{"name": "Other org day", "first_day": "2026-10-05", "last_day": "2026-10-05"}]},
        "reason": "Synthetic other-org date set",
    })["record"]
    with transaction(owner, write=True) as db:
        sibling_set = m.DateSet(
            department_id=sibling["id"],
            name="Sibling synthetic date set",
            entries=[{"id": str(uuid4()), "name": "Sibling day", "repeat": "once",
                      "first_day": "2026-10-05", "last_day": "2026-10-05", "overrides": []}],
        )
        db.add(sibling_set)
        db.flush()
        sibling_set_id = sibling_set.id
    client = h.client("coordinator")
    with transaction(h.app.state.engine) as db:
        actor = authenticate(db, client.cookies["rota_session"])
        data = _context(db, actor, h.seed["people"][0], date(2026, 10, 4), date(2026, 10, 11))
    assert set(data["date_sets"]) == {own_set["id"]}
    assert other_set["id"] not in data["date_sets"]
    assert sibling_set_id not in data["date_sets"]


def test_shared_rule_map_body_stays_with_its_rota(tenants):
    h, _, other, _ = tenants
    a = h.seed['people'][0]
    h.policy({'kind': 'max_hours', 'hours': 40, 'window_days': 7}, {'person_id': a})
    w = h.workspace('Shared rule map (test)')
    w = h.shift(w, people=[a])['workspace']
    path = f"/api/workspaces/{w['id']}/rule-map"
    shared = h.client('coordinator').get(path)
    assert shared.status_code == 200 and a in shared.text
    for role in ('admin', 'coordinator', 'approver', 'auditor'):
        response = h.client(OTHER + role).get(path)
        assert response.status_code == 404 and a not in body(response) and w['id'] not in body(response)
    for role in ('staff', 'operator'):
        assert h.client(role).get(path).status_code == 403


def test_retired_policy_filter_cannot_resolve_other_departments_or_tenants(tenants):
    h, owner, other, sibling = tenants
    with transaction(owner, write=True) as db:
        local, adjacent, foreign = (str(uuid4()) for _ in range(3))
        for ident, department, actor in (
            (local, h.seed['department_id'], h.seed['identities']['coordinator']),
            (adjacent, sibling['id'], h.seed['identities']['coordinator']),
            (foreign, other['department_id'], other['identities'][OTHER + 'coordinator']),
        ):
            db.add(m.Policy(id=ident, department_id=department, status='retired', active=False,
                            name='Synthetic other rule', kind='min_rest', owner='Test owner', source='Test',
                            definition={'rule': {'kind': 'min_rest', 'hours': 10}},
                            starts_on=date(2026, 10, 1), created_by=actor))
    path = '/api/policies?status=retired&effective=true&policy_id='
    own = h.get('auditor', path + local)
    assert [p['id'] for p in own['policies']] == [local] and set(own['effective']) == {local}
    missing = h.get('auditor', path + str(uuid4()))
    assert missing['policies'] == [] and missing['effective'] == {}
    for ident in (adjacent, foreign):
        assert h.get('auditor', path + ident) == missing


def test_historical_rule_audit_does_not_resolve_out_of_department(tenants):
    h, owner, other, sibling = tenants
    name = 'Synthetic rule in another department'
    seed = h.seed
    with transaction(owner, write=True) as db:
        for department_id in (other['department_id'], sibling['id']):
            actor_id = other['identities'][OTHER + 'coordinator'] if department_id == other['department_id'] else seed['identities']['coordinator']
            policy = m.Policy(department_id=department_id, name=name, kind='min_rest', definition={},
                owner='Test owner', source='Synthetic policy', starts_on=date(2026, 10, 1), created_by=actor_id)
            db.add(policy)
            db.flush()
            saved = {'id': policy.id, 'name': name, 'revision': policy.revision}
            receipt = m.CommandReceipt(department_id=department_id, actor_id=actor_id, command_kind='policy.create',
                required_roles=['coordinator'], key=str(uuid4()), payload_hash='synthetic', result={'record': saved})
            db.add(receipt)
            db.add(m.DefinitionHistory(department_id=department_id, kind='policy', object_id=policy.id,
                object_revision=policy.revision, snapshot=saved, actor_id=actor_id, reason='Synthetic policy'))
            db.flush()
            db.add(m.AuditEvent(department_id=seed['department_id'], actor_id=seed['identities']['coordinator'],
                action='policy.create', target_id=policy.id, detail={'receipt_id': receipt.id},
                reason='Unresolved audit reference', correlation_id='synthetic-unresolved-audit'))
    rows = h.get('auditor', '/api/audit?people=false&action=policy')['events']
    assert len(rows) == 2
    assert all(row['summary'] == 'added a rule' and row['target_label'] is None for row in rows)
    assert name not in h.client('auditor').get('/api/audit.csv?action=policy').text


def test_leave_import_treats_foreign_people_and_types_as_unknown(tenants):
    h, owner, other, _ = tenants
    person = h.seed['people'][0]
    foreign_person = other['people'][0]
    leave_type = h.get('admin', '/api/catalogues')['leave_types'][0]['id']
    foreign_type = h.get(OTHER + 'admin', '/api/catalogues')['leave_types'][0]['id']
    line = {'person_id': person, 'leave_type_id': leave_type,
            'start': '2027-01-12T00:00:00Z', 'end': '2027-01-14T00:00:00Z'}
    private_note = 'Synthetic second organisation leave note'
    foreign_leave = h.command(OTHER + 'coordinator', 'availability.record', {
        **line, 'person_id': foreign_person, 'leave_type_id': foreign_type,
        'kind': 'recorded_leave', 'private_reason': private_note,
    })['record']

    def rows():
        with transaction(owner) as db:
            return set(db.execute(select(m.Availability.id, m.Availability.revision, m.Availability.retracted)))

    def bulk_body(candidate):
        return {'item_kind': 'availability.record', 'leave_import_retractions': {}, 'reason': 'Synthetic import',
                'items': [{'payload': {**candidate, 'kind': 'recorded_leave', 'private_reason': 'Synthetic import'}}]}

    def no_foreign_data(response):
        assert all(value not in response for value in (foreign_person, foreign_type, foreign_leave['id'], private_note))

    before = rows()
    role = 'coordinator'
    client = h.client(role)
    preview = client.post('/api/commands/preview', json={'kind': 'bulk.apply', 'payload': bulk_body(line)})
    assert preview.status_code == 200, preview.text
    fingerprint = preview.json()['source_fingerprint']

    for field, foreign, problem in [
        ('person_id', foreign_person, 'No person with this name or number.'),
        ('leave_type_id', foreign_type, 'No leave type named like this.'),
    ]:
        candidates = [{**line, field: value} for value in (foreign, str(uuid4()))]
        checked = client.post('/api/bulk/leave-file/check', json=candidates)
        assert checked.status_code == 200, checked.text
        assert checked.json() == [{'problem': problem}] * 2
        no_foreign_data(checked.text)
        refused = [h.command(role, 'bulk.apply', bulk_body(candidate), status=409,
                             expected_fingerprint=fingerprint) for candidate in candidates]
        assert refused[0]['error'] == refused[1]['error']
        assert refused[0]['error']['code'] == 'STALE_PREVIEW'
        assert refused[0]['error']['details']['failed_index'] == 0
        no_foreign_data(json.dumps(refused))
    assert rows() == before


def test_two_organisations_see_nothing_of_each_other_and_probes_change_nothing(tenants):
    h, owner, other, sibling = tenants
    seed = h.seed
    mine = content(h, "", seed["services"][0], seed["locations"][0], seed["type"], seed["people"][0], "First-org")
    theirs = content(h, OTHER, other["service"], other["location"], other["type"], other["people"][0], "Second-org")
    first_ids = {seed["organisation_id"], seed["department_id"], sibling["id"], *seed["people"],
                 *(v for v in mine.values() if not v.startswith("/"))}
    second_ids = {other["organisation_id"], other["department_id"], *other["people"], *other["identities"].values(),
                  *(v for v in theirs.values() if not v.startswith("/"))}

    # Lists, search, counts, history and feeds read from each side carry nothing of the other. The second
    # organisation reads first: its own sign-ins and reads are its activity, not a side effect of the probes.
    assert leaks(h, [OTHER + r for r in ROLES[:5]], first_ids | {"First-org"},
                 READS + ("/api/requests/all?q=First-org",)) == []
    job = h.get(OTHER + "coordinator", "/api/jobs/" + theirs["job"])["job"]
    assert job["status"] in ("succeeded", "completed", "failed") and not any(i in json.dumps(job) for i in first_ids)
    before = digest(owner, other["organisation_id"], [other["department_id"]])
    searches = ("/api/requests/all?q=Second-org", "/api/search/references?collection=people&kind=people&q=Fictional")
    assert leaks(h, ROLES, second_ids | {"Second-org", "Fictional member B"}, READS + searches) == []
    feed = TestClient(h.app, base_url=h.settings.public_origin)
    assert not any(marker in feed.get(mine["feed"]).text for marker in second_ids | {"Second-org"})

    # Direct fetches of the other organisation's records find nothing, whoever asks.
    direct = ["/api/workspaces/" + theirs["workspace"], "/api/workspaces/" + theirs["workspace"] + "/summary",
              "/api/workspaces/" + theirs["workspace"] + "/summary?view=worker",
              "/api/workspaces/" + theirs["workspace"] + "/review", "/api/jobs/" + theirs["job"],
              "/api/jobs/" + theirs["job"] + "/evidence", "/api/content/" + theirs["notice"] + "/receipts",
              "/api/people/" + other["people"][0] + "/rotations?start=2026-10-01&end=2026-10-31",
              "/api/people/" + other["people"][0] + "/scheduling-facts",
              f"/api/workspaces/{theirs['workspace']}/shifts/{theirs['shift']}/history"]
    for role in ROLES:
        for path in direct:
            response = h.client(role).get(path)
            assert response.status_code in (403, 404), (role, path, response.status_code)

    # Writes aimed at the other organisation are refused and leave every row it owns as it was.
    refused = (403, 404, 409, 422)
    h.command("coordinator", "workspace.archive", {"reason": "Cross-organisation attempt"}, theirs["workspace"], 1,
              status=refused)
    h.command("coordinator", "job.cancel", {}, theirs["job"], 1, status=refused)
    h.command("approver", "request.decide", {"decision": "approve", "reason": "Cross-organisation attempt"},
              theirs["request"], 1, status=refused)
    h.command("admin", "role.grant", {"identity_id": other["identities"][OTHER + "staff"], "role": "staff",
                                      "starts_on": "2020-01-01", "reason": "Cross-organisation attempt"},
              status=refused)
    after = digest(owner, other["organisation_id"], [other["department_id"]])
    assert [name for name in before if after[name] != before[name]] == []


def test_capacity_dates_stay_with_authorised_generation_readers(tenants):
    h, owner, _, _ = tenants
    draft = h.workspace()
    job = h.command('coordinator', 'job.create', {'kind': 'generation', 'workspace_id': draft['id']},
                    revision=draft['revision'])['job']
    dates = [{'date': '2026-10-06', 'code': 'UNAVAILABLE'}]
    with transaction(owner, write=True) as db:
        stored = db.get(m.Job, job['id'])
        stored.result = {'diagnostics': [{'code': 'QUOTA_STRUCTURAL_SHORTFALL', 'blocked_dates': dates,
                                          'person_id': h.seed['people'][0], 'required': 2, 'available_upper_bound': 1}]}
        stored.status = 'succeeded'
    for suffix in ('', '?full=true'):
        path = '/api/jobs/' + job['id'] + suffix
        [proof] = h.get('coordinator', path)['job']['result']['diagnostics']
        assert proof['blocked_dates'] == dates
        for role, status in (('staff', 403), ('approver', 403), (OTHER + 'coordinator', 404)):
            assert 'blocked_dates' not in str(h.get(role, path, status=status))


def test_unclaimed_validation_retry_stays_with_authorised_draft_editors(tenants, monkeypatch):
    h, owner, _, _ = tenants
    now = freeze_clock(monkeypatch)
    draft = h.workspace()
    payload = {'kind': 'validation', 'workspace_id': draft['id']}
    job = h.command('coordinator', 'job.create', payload, revision=draft['revision'])['job']
    freeze_clock(monkeypatch, now + timedelta(seconds=h.settings.worker_heartbeat_max_age_seconds + 1))
    path = '/api/jobs/' + job['id'] + '/status'
    for role, refusal in ((OTHER + 'coordinator', 404), ('approver', 403)):
        h.get(role, path, status=refusal)
        h.command(role, 'job.create', payload, revision=draft['revision'], status=refusal)
        assert job['id'] not in str(h.get(role, '/api/jobs?status=failed'))
    with transaction(owner) as db:
        assert db.get(m.Job, job['id']).revision == job['revision']
    assert h.get('coordinator', path)['job']['error_code'] == 'CHECK_NOT_STARTED'
    new = h.command('coordinator', 'job.create', payload, revision=draft['revision'])['job']
    assert new['id'] != job['id'] and new['requested_by'] == h.seed['identities']['coordinator']


def test_draft_configuration_items_stay_in_their_department_and_organisation(tenants):
    """Issue 195: the per-item read and commands resolve only the draft's own department rows."""
    h, owner, other, sibling = tenants
    with transaction(owner, write=True) as db:
        foreign = m.Category(department_id=sibling["id"], name="Sibling department rank (test)", **EFFECTIVE)
        db.add(foreign)
        db.flush()
        foreign_id = foreign.id
    category = h.configure("categories", {"name": "Own department rank (test)", "starts_on": "2020-01-01"})["record"]
    draft = h.workspace("Per-item isolation (test)")
    h.configure("categories", {"name": "Own department rank renamed (test)", "starts_on": "2020-01-01"},
                category["id"], category["revision"])
    with transaction(owner, write=True) as db:
        db.get(m.Category, foreign_id).name = "Sibling department rank renamed (test)"
        db.get(m.Organisation, h.seed["organisation_id"]).input_revision += 1
    path = f"/api/workspaces/{draft['id']}/inputs"
    preview = h.get("coordinator", path)
    assert [row["item"] for row in preview["items"]] == [f"categories.{category['id']}"]
    text = json.dumps(preview)
    assert foreign_id not in text and "Sibling department rank" not in text and sibling["id"] not in text
    token = preview["items"][0]["comparison_hash"]
    refused = h.command("coordinator", "workspace.input.use_default", {
        "items": [f"categories.{foreign_id}"], "comparison_hash": token}, draft["id"], draft["revision"], status=409)
    assert refused["error"]["code"] == "INPUT_ITEM_MISSING"
    for role in ("coordinator", "admin"):
        response = h.client(OTHER + role).get(path)
        assert response.status_code in (403, 404) and draft["id"] not in body(response)
        denied = h.command(OTHER + role, "workspace.input.keep", {"group": "duties", "comparison_hash": token},
                           draft["id"], draft["revision"], status=(403, 404))
        assert denied["error"]["code"] in {"NOT_FOUND", "FORBIDDEN"}
    assert h.detail(draft)["workspace"].get("input_entries") is None


def test_reconciliation_scopes_the_whole_receipt_before_any_section(tenants):
    h, owner, other, sibling = tenants
    workspace = h.workspace()
    with transaction(owner, write=True) as db:
        local, adjacent = [m.Person(organisation_id=h.seed['organisation_id'], display_name=name)
                           for name in ('Retired local attribution', 'Outside this department')]
        db.add_all([local, adjacent])
        db.flush()
        for person, department in ((local, h.seed['department_id']), (adjacent, sibling['id'])):
            db.add(m.DefinitionHistory(department_id=department, kind='people', object_id=person.id,
                object_revision=1, actor_id=h.seed['identities']['admin'], snapshot={}, reason='Synthetic history'))
        job_id, local_id = str(uuid4()), local.id
        outside = [adjacent.id, other['people'][0]]
        facts = [{'id': str(index), 'kind': 'wishes', 'change': 'added', 'person_id': local_id,
                  'person_name': local.display_name} for index in range(101)]
        conflict = {'bundle_id': 'selection', 'shift_id': str(uuid4()), 'person_ids': [local_id],
                    'addition_indexes': [0], 'removal_indexes': [], 'code': 'UNAVAILABLE'}
        receipt = {'id': 'initial', 'status': 'ready', 'job_id': job_id, 'source_fingerprint': 'frozen',
                   'population_people': [local_id], 'changed_facts': facts, 'changed_fact_count': len(facts),
                   'conflicting_placements': [conflict], 'conflicting_placement_count': 1}
        raw = {'status': 'candidate_feasible', 'reconciliation': receipt}
        db.add(m.Job(id=job_id, department_id=h.seed['department_id'], workspace_id=workspace['id'],
                    requested_by=h.seed['identities']['coordinator'], kind='generation', status='succeeded',
                    input_fingerprint='frozen', input_snapshot={}, result=raw))

    path = '/api/jobs/' + job_id
    history = '/api/jobs?workspace_id=' + workspace['id']
    client = h.client('coordinator')
    initial = client.get(history)
    assert initial.json()['jobs'][0]['result']['reconciliation']['population_people'] == [local_id]
    assert h.get('coordinator', path + '/reconciliation?offset=100')['changed_facts'] == facts[-1:]
    tag = initial.headers['etag']
    for ident in outside:
        for replacement in (False, True):
            for change in ({'job_id': str(uuid4())}, {'source_fingerprint': 'another'},
                           {'population_people': [ident]}, {'conflicting_placements': [{**conflict, 'person_ids': [ident]}]},
                           *({'changed_facts': [dict(fact, **fields) if i == pos else fact for i, fact in enumerate(facts)]}
                             for pos in (0, 100) for fields in (
                                {'person_id': ident, 'person_name': 'Retained outside subject'},
                                {'before': {'person_amounts': {ident: 1}}},
                                {'after': {'person_amounts': {ident: 2}}}))):
                changed = {**receipt, **change, 'id': 'new' if replacement else 'initial'}
                with transaction(owner, write=True) as db:
                    db.execute(m.Job.__table__.update().where(m.Job.id == job_id).values(
                        result={**raw, 'reconciliation': changed}))
                miss = client.get(history, headers={'If-None-Match': tag})
                assert miss.status_code == 200
                tag = miss.headers['etag']
                assert client.get(history, headers={'If-None-Match': tag}).status_code == 304
                views = [miss.json()['jobs'][0], *(h.get('coordinator', path + suffix)['job']
                         for suffix in ('', '?full=true', '/status'))]
                assert all(not view.get('reconciliation') and 'reconciliation' not in view['result'] for view in views)
                for suffix in ('?limit=1', '?offset=100', '?section=conflicting_placements'):
                    page = h.get('coordinator', path + '/reconciliation' + suffix)
                    assert page['receipt_id'] is None and page['total'] == 0 and not page['has_more']
                    assert not page.get('changed_facts') and not page.get('conflicting_placements')
                home = h.get('coordinator', '/api/home/rotas?start=2026-10-01&end=2026-11-01')['workspaces']
                proposal = next(row for row in home if row['id'] == workspace['id']).get('proposal')
                assert proposal and proposal['reconciliation'] is None
                assert ident not in json.dumps([views, proposal]) and 'Retained outside subject' not in json.dumps(views)


def test_rule_changes_before_publishing_stay_in_their_department(tenants):
    """Each publisher is told of their own department's rules only, on the page, in the dialog and in the audit entry."""
    from .test_rule_changes_before_publishing import LIMIT

    h, owner, other, _sibling = tenants
    places = [(h.seed["services"][0], h.seed["locations"][0]), (other["service"], other["location"])]
    rotas, rules = [], []
    for prefix, (service, location), marker in zip(("", OTHER), places, ("Synthetic A", "Synthetic B")):
        typ = h.configure("assignment_types", {"name": "Needs nobody", "starts_on": "2020-01-01",
            "definition": {"requirements": [{"minimum": 0, "maximum": 2}]}}, role=prefix + "admin")["record"]["id"]
        rota = h.command(prefix + "coordinator", "workspace.create", {"name": marker, "starts_on": "2026-10-04", "ends_on": "2026-10-11"})["workspace"]
        rota = h.command(prefix + "coordinator", "shift.create", {"workspace_id": rota["id"], "assignment_type_id": typ, "location_id": location,
            "service_ids": [service], "start": "2026-10-05T08:00:00+00:00", "end": "2026-10-05T12:00:00+00:00", "attributes": {},
            "participants": []}, revision=rota["revision"])["workspace"]
        for action, role in (("submit", "coordinator"), ("approve", "approver")):
            revision = h.get(prefix + "coordinator", "/api/workspaces/" + rota["id"])["workspace"]["revision"]
            h.command(prefix + role, "workspace." + action, {"reason": "Synthetic decision"}, rota["id"], revision)
        rotas.append(rota["id"])
    for prefix, marker in (("", "Synthetic rule A"), (OTHER, "Synthetic rule B")):
        proposal = h.command(prefix + "coordinator", "policy.create", {"name": marker, "owner": "Synthetic owner", "source": "Synthetic source",
            "starts_on": "2020-01-01", "definition": {"rule": LIMIT, "scope": {}, "severity": "advisory", "exception_allowed": False}})["record"]
        rules.append(h.command(prefix + "approver", "policy.activate", {"reason": "Independent review"}, proposal["id"], proposal["revision"])["record"]["id"])
    for prefix, rota, rule, foreign in (("", rotas[0], rules[0], rotas[1]), (OTHER, rotas[1], rules[1], rotas[0])):
        for query in ("", "?view=compact"):
            found = h.get(prefix + "approver", f"/api/workspaces/{rota}{query}")["rule_changes"]
            assert [row["id"] for key in ("changed", "not_checked") for row in found[key]] == [rule]
            assert h.get(prefix + "approver", f"/api/workspaces/{foreign}{query}", status=404)["error"]["code"] == "NOT_FOUND"
        revision = h.get(prefix + "coordinator", "/api/workspaces/" + rota)["workspace"]["revision"]
        h.command(prefix + "coordinator", "workspace.publish", {"reason": "Synthetic publication"}, rota, revision)
    with transaction(owner) as db:
        kept = {entry.target_id: entry.detail["rule_changes"] for entry in db.scalars(
            select(m.AuditEvent).where(m.AuditEvent.action == "workspace.publish"))}
    assert {rota: [row["id"] for key in ("changed", "not_checked") for row in kept[rota].get(key, [])] for rota in rotas} == dict(
        zip(rotas, [[rule] for rule in rules]))


def test_an_operation_key_never_says_that_another_organisation_saved(tenants):
    """The same key in two organisations is two operations: each account reads, repeats and counts only its own (#4637)."""
    h, owner, _other, _sibling = tenants
    key, records = str(uuid4()), {}
    proposal = {"name": "Synthetic uncertain proposal", "owner": "Synthetic owner", "source": "Synthetic source",
                "starts_on": "2026-10-01", "definition": {"rule": {"kind": "max_duties", "maximum": 6}}}
    for prefix in ("", OTHER):
        assert h.committed(prefix + "coordinator", key) is None
        records[prefix] = h.command(prefix + "coordinator", "policy.create", proposal, key=key)["record"]["id"]
    for prefix in ("", OTHER):
        assert h.committed(prefix + "coordinator", key)["record"]["id"] == records[prefix]
        assert h.command(prefix + "coordinator", "policy.create", proposal, key=key)["record"]["id"] == records[prefix]
    with transaction(owner) as db:
        stored = {row.id: row.department_id for row in db.scalars(select(m.Policy).where(m.Policy.name == proposal["name"]))}
    assert set(stored) == set(records.values()) and len(set(stored.values())) == 2


def test_leave_return_cannot_match_or_withdraw_a_shared_person_in_another_department(tenants):
    from .test_leave_return import URL, body, example

    h, owner, _, sibling = tenants
    values, local, line, _ = example(h, owner)
    with transaction(owner, write=True) as db:
        source = db.get(m.Availability, local['id'])
        other_type = db.scalar(select(m.LeaveType).where(
            m.LeaveType.department_id == sibling['id'], m.LeaveType.short_code == line['leave_type']))
        foreign = m.Availability(department_id=sibling['id'], person_id=values['person_id'],
            recorded_by=h.seed['identities']['coordinator'], kind=source.kind, leave_type_id=other_type.id,
            start=source.start, end=source.end, private_reason='Confidential sibling note')
        db.add(foreign)
        db.flush()
        target = foreign.id
    client = h.client('coordinator')
    match = client.post(URL, json=[line])
    assert match.status_code == 200 and match.json()[0]['item']['target_id'] == local['id']
    assert target not in match.text and 'Confidential sibling note' not in match.text
    change = body({**match.json()[0]['item'], 'target_id': target})
    refused = client.post('/api/commands/preview', json={'kind': 'bulk.apply', 'payload': change})
    assert refused.status_code == 409 and refused.json()['error']['code'] == 'STALE_PREVIEW'
    assert target not in refused.text
    with transaction(owner) as db:
        assert not db.get(m.Availability, target).retracted
