"""Prove the PR gate discovers storage independently of its ownership declarations."""
from pathlib import Path

import pytest
from sqlalchemy import Column, JSON, LargeBinary, MetaData, Table

from apps.api.models import Base
from packages.contracts import tenancy
from scripts import check_tenancy as check


def test_repository_ownership():
    check.check_repository()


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


def test_tenancy_check_script_requires_critical_review():
    patterns = (Path("ci/review_required_paths.txt").read_text(encoding="utf-8").splitlines())
    assert "scripts/check_tenancy.py" in patterns
