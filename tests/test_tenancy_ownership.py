"""Prove the PR gate discovers storage independently of its ownership declarations."""
from pathlib import Path

import pytest
from sqlalchemy import Column, JSON, LargeBinary, MetaData, Table

from apps.api.models import Base
from packages.contracts import tenancy
from scripts import check_tenancy as check

pytestmark = pytest.mark.invariant


def test_repository_ownership():
    check.check_repository()


@pytest.mark.parametrize("statement", [
    "ALTER TABLE jobs ENABLE ROW LEVEL SECURITY", "ALTER TABLE jobs NO FORCE ROW LEVEL SECURITY",
    "CREATE POLICY organisation_owner ON jobs USING (true)", "drop policy organisation_owner on jobs",
])
def test_undeclared_row_security_migration(statement):
    migrations = dict.fromkeys(tenancy.ROW_SECURITY_MIGRATIONS, "CREATE POLICY")
    check.check_row_security(migrations)
    with pytest.raises(ValueError, match="9999_new"):
        check.check_row_security({**migrations, "9999_new": f'op.execute("{statement}")'})


def test_test_sign_ins_are_platform_data_but_person_flags_belong_to_people():
    tables = Base.metadata.tables
    identity, person = tables["test_classifications"], tables["person_test_classifications"]
    assert tenancy.TABLES[identity.name].owner.kind == "platform"
    assert not identity.c.identity_id.nullable and "person_id" not in identity.c
    assert {fk.target_fullname for fk in identity.foreign_keys} == {"identities.id"}
    assert tenancy.TABLES[person.name].owner == tenancy.via("person_id", "people")
    assert not person.c.organisation_id.nullable and not person.c.person_id.nullable
    constraint, = person.foreign_key_constraints
    assert [(fk.parent.name, fk.target_fullname) for fk in constraint.elements] == [
        ("organisation_id", "people.organisation_id"), ("person_id", "people.id")]
    assert tenancy.CACHES["session:person_test_flags"] == tenancy.scoped("people")
    assert tenancy.CACHES["session:identity_test_flags"].kind == "platform"


def test_undeclared_model():
    metadata = MetaData()
    Table("new_records", metadata)
    with pytest.raises(ValueError, match="new_records"):
        check.check_tables({**Base.metadata.tables, **metadata.tables}, tenancy.TABLES)


@pytest.mark.parametrize("column_type", [JSON, LargeBinary])
def test_undeclared_stored_column(column_type):
    jobs = Base.metadata.tables["jobs"].to_metadata(MetaData())
    jobs.append_column(Column("new_payload", column_type))
    with pytest.raises(ValueError, match="new_payload"):
        check.check_tables({**Base.metadata.tables, "jobs": jobs}, tenancy.TABLES)


@pytest.mark.parametrize("source, error", [
    ('op.create_table("new_records", sa.Column("id", sa.Integer))', "new_records"),
    ('op.create_table(table_name="new_records")', "new_records"),
    ('op.create_table(computed_name())', "dynamic"),
    ('op.add_column("jobs", sa.Column("new_payload", sa.JSON()))', "new_payload"),
])
def test_undeclared_migration(source, error):
    with pytest.raises(ValueError, match=error):
        check.check_migration(source)


@pytest.mark.parametrize("source, error", [
    ('m.Job(kind="new_job")', "new_job"),
    ('from apps.api.models import Job as Task\nTask(kind="new_job")', "new_job"),
    ('NEW_JOB_KIND = "new_job"', "new_job"),
    ('Job(kind="validation" if ready else "new_job")', "new_job"),
    ('values = dict(kind="new_job")\nm.Job(**values)', "new_job"),
    ('Job(kind=choose())', "dynamic"),
    ('cached(db, ids, "new_projection", stamps)', "new_projection"),
    ('cached_department(db, actor, kind="new_projection")', "new_projection"),
    ('from .read_projections import cached as read\nread(db, ids, "new_projection")', "new_projection"),
    ('WorkspaceReadProjection(kind="new_projection")', "new_projection"),
    ('db.info.setdefault("new_memo", {})', "new_memo"),
    ('@lru_cache(maxsize=1)\ndef lookup(): pass', "lookup"),
    ('NEW_CACHE = {}', "NEW_CACHE"),
    ('CACHE_NAMESPACE = "future"', "CACHE_NAMESPACE"),
    ('NEW_FORMAT = 1', "NEW_FORMAT"),
    ('with open(path, "w") as output: pass', "open"),
    ('target.write_bytes(data)', "write_bytes"),
])
def test_undeclared_registration(source, error):
    with pytest.raises(ValueError, match=error):
        check.check_python(Path("apps/api/example.py"), source)


@pytest.mark.parametrize("source", [
    'localStorage.setItem("new_key", JSON.stringify(value))',
    'caches.open("new_key")',
    'const new_keyCache=new Map()',
    'store(sessionStorage,new_key,JSON.stringify(value))',
])
def test_undeclared_browser_storage(source):
    with pytest.raises(ValueError, match="new_key"):
        check.check_web(Path("apps/web/src/sample.ts"), source)


def test_stale_table():
    with pytest.raises(ValueError, match="removed_table"):
        check.check_tables(Base.metadata.tables, {**tenancy.TABLES, "removed_table": tenancy.TABLES["jobs"]})


@pytest.mark.parametrize("owner", [
    tenancy.Owner(""),
    tenancy.Owner("platform", reason=" "),
    tenancy.Owner("organisation"),
    tenancy.Owner("organisation", scope="id"),
    tenancy.via("missing", "departments"),
    tenancy.via("department_id", "identities"),
    tenancy.via("department_id", "workspaces"),
])
def test_invalid_owner(owner):
    tables = {**tenancy.TABLES, "jobs": tenancy.Table(owner, tenancy.TABLES["jobs"].stored)}
    with pytest.raises(ValueError, match="jobs"):
        check.check_tables(Base.metadata.tables, tables)


@pytest.mark.parametrize("inventory,key,source", [
    (tenancy.JOB_PAYLOADS, "validation", 'Job(kind="validation")'),
    (tenancy.CACHES, "projection:home", 'cached_department(db, actor, "home")'),
    (tenancy.FORMATS_BY_WRITER, "api/snapshots:COVER_EVIDENCE_FORMAT", "COVER_EVIDENCE_FORMAT = 2"),
])
def test_missing_storage_scope(monkeypatch, inventory, key, source):
    monkeypatch.setitem(inventory, key, tenancy.Owner("organisation"))
    with pytest.raises(ValueError, match=key):
        check.check_python(Path("apps/api/snapshots.py"), source)
