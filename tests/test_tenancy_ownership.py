"""Prove the PR gate discovers storage independently of its ownership declarations."""
from pathlib import Path
import re

import pytest
from sqlalchemy import Column, ForeignKey, Integer, JSON, LargeBinary, MetaData, String, Table

from apps.api.models import Base
from packages.contracts import tenancy
from scripts import check_tenancy as check

pytestmark = pytest.mark.invariant


def test_repository_ownership():
    check.check_repository()
    assert tenancy.CACHES["session:_staffing_stamp_meta"] == tenancy.scoped("workspaces")


def test_parallel_tenancy_batches_match_serial_and_surface_violations(monkeypatch, tmp_path):
    paths = [tmp_path / f"mod_{i}.py" for i in range(6)]
    for i, path in enumerate(paths):
        path.write_text(f"VALUE_{i} = {i}\n" * (i + 1), encoding="utf-8")
    buckets = check._lpt_buckets(paths, 2)
    assert len(buckets) == 2
    assert {p for bucket in buckets for p in bucket} == set(paths)
    # Injecting an undeclared store into one file in a batch must still fail loudly.
    bad = tmp_path / "apps/api/leak.py"
    bad.parent.mkdir(parents=True)
    bad.write_text("LEAK_CACHE = {}\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ValueError, match="undeclared api/leak:LEAK_CACHE in tenancy.py"):
        check._check_python_batch([Path("apps/api/leak.py")])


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


EXAMPLE = Path("apps/api/example.py")
# Process-wide stores: refused until declared, then registered under the printed key.
STORES = {
    "class attribute": ('class Holder:\n    STORE = {}', "Holder.STORE"),
    "nested class attribute": ('class Outer:\n    class Inner:\n        STORE = []', "Outer.Inner.STORE"),
    "class variable": ('class Holder:\n    STORE: ClassVar[dict] = {}', "Holder.STORE"),
    "class memo": ('import functools\nclass Holder:\n    @functools.cache\n    def STORE(self): pass', "Holder.STORE"),
    "conditional": ('if flag:\n    STORE = {}', "STORE"),
    "try block": ('try:\n    STORE = {}\nexcept ImportError:\n    pass', "STORE"),
    "except block": ('try:\n    import optional\nexcept ImportError:\n    STORE = {}', "STORE"),
    "loop block": ('for _ in range(1):\n    STORE = set()', "STORE"),
    "unpacked list": ('[STORE, other] = {}, 1', "STORE"),
    "nested unpacking": ('(STORE, (other, rest)) = ([], (1, 2))', "STORE"),
    "annotated": ('STORE: dict[str, int] = {}', "STORE"),
    "list": ('STORE = []', "STORE"),
    "list call": ('STORE = list()', "STORE"),
    "set": ('STORE = set()', "STORE"),
    "counter": ('from collections import Counter\nSTORE = Counter()', "STORE"),
    "deque": ('from collections import deque\nSTORE = deque(maxlen=10)', "STORE"),
    "chain map": ('import collections\nSTORE = collections.ChainMap()', "STORE"),
    "weak values": ('import weakref\nSTORE = weakref.WeakValueDictionary()', "STORE"),
    "weak set": ('from weakref import WeakSet\nSTORE = WeakSet()', "STORE"),
    "renamed decorator": ('from functools import lru_cache as memo\n@memo(maxsize=1)\ndef STORE(): pass', "STORE"),
    "renamed module": ('import functools as tools\n@tools.cache\ndef STORE(): pass', "STORE"),
    "direct cache": ('from functools import lru_cache\nSTORE = lru_cache(maxsize=1)(compute)', "STORE"),
    "global cache": ('import functools\ndef build():\n    global STORE\n    STORE = functools.cache(compute)', "STORE"),
    "global store": ('def reset():\n    global STORE\n    STORE = {}', "STORE"),
    "app factory closure": ('def create_app():\n    STORE = {}\n    def route():\n        return STORE\n'
                            '    return route', "STORE"),
    "app factory block": ('def create_app():\n    if flag:\n        STORE = []\n    @app.get("/")\n    def route():\n'
                          '        STORE.append(1)\n    return app', "STORE"),
    "fastapi factory": ('from fastapi import FastAPI\ndef build():\n    app = FastAPI()\n    STORE = {}\n'
                        '    app.get("/")(lambda: STORE)\n    return app', "STORE"),
    "app state": ('def create_app():\n    app = App()\n    app.state.STORE = {}\n    return app', "app.state.STORE"),
    "request app state": ('def route(request):\n    request.app.state.STORE = {}', "app.state.STORE"),
}
# File writers: key is the enclosing function and the call.
WRITERS = {
    "zip archive": ('import zipfile\nwith zipfile.ZipFile(path, "w") as archive: pass', "module:ZipFile"),
    "zip append": ('from zipfile import ZipFile\nZipFile(path, mode="a")', "module:ZipFile"),
    "tar archive": ('import tarfile\nwith tarfile.open(path, "w:gz") as archive: pass', "module:open"),
    "gzip file": ('import gzip\ngzip.open(path, "wt")', "module:open"),
    "computed mode": ('mode = "w" if fresh else "a"\nwith open(path, mode) as output: pass', "module:open"),
    "caller's mode": ('def save(path, mode):\n    open(path, mode)', "save:open"),
    "path computed mode": ('mode = "r" if old else "w"\npath.open(mode)', "module:open"),
    "os create": ('import os\nos.open(path, os.O_WRONLY | os.O_CREAT)', "module:open"),
    "file copy": ('import shutil\nshutil.copyfile(source, target)', "module:copyfile"),
    "renamed copy": ('from shutil import copy2 as clone\nclone(source, target)', "module:clone"),
    "tree copy": ('import shutil\nshutil.copytree(source, target)', "module:copytree"),
    "file move": ('import shutil\nshutil.move(source, target)', "module:move"),
    "sqlite file": ('import sqlite3\nconnection = sqlite3.connect(path)', "module:connect"),
    "shelve file": ('import shelve\nshelve.open(path)', "module:open"),
    "dbm file": ('import dbm\ndbm.open(path, "c")', "module:open"),
    "log file": ('import logging\nhandler = logging.FileHandler(path)', "module:FileHandler"),
    "rotating log": ('from logging.handlers import RotatingFileHandler\nRotatingFileHandler(path)',
                     "module:RotatingFileHandler"),
    "timed log": ('import logging.handlers\nlogging.handlers.TimedRotatingFileHandler(path)',
                  "module:TimedRotatingFileHandler"),
    "log config": ('import logging\nlogging.basicConfig(filename=path)', "module:basicConfig"),
}


@pytest.mark.parametrize("inventory, source, key", [
    *((tenancy.CACHES, *shape) for shape in STORES.values()),
    *((tenancy.FORMATS_BY_WRITER, *shape) for shape in WRITERS.values()),
], ids=[*STORES, *WRITERS])
def test_store_needs_declared_owner(monkeypatch, inventory, source, key):
    key = f"api/example:{key}"
    with pytest.raises(ValueError, match=f"undeclared {re.escape(key)} in"):
        check.check_python(EXAMPLE, source)
    monkeypatch.setitem(inventory, key, tenancy.scoped("departments"))
    assert key in check.check_python(EXAMPLE, source)


def test_unknown_unpacked_value_is_refused():
    with pytest.raises(ValueError, match="dynamic registration: unpacked make_pair"):
        check.check_python(EXAMPLE, 'STORE, other = make_pair()')


@pytest.mark.parametrize("source", [
    'NAMES = ("a", "b")',
    'NAMES = ["a", "b"]',
    'NAMES = {"a": 1}',
    'NAMES = dict(a=1)',
    'NAMES = frozenset()',
    'key, _, rest = text.partition(":")',
    'def f():\n    seen = {}\n    return seen',
    'def create_app():\n    def route():\n        rows = []\n        return rows\n    return route',
    'def create_app():\n    pending = []\n    return pending',
    'class Model(BaseModel):\n    tags: list[str] = []',
    'class Clause:\n    inherit_cache = True',
    'def route(request):\n    request.state.seen = {}',
    'import zipfile\nzipfile.ZipFile(path)',
    'import zipfile\nzipfile.ZipFile(path, "r")',
    'import tarfile\ntarfile.open(path, "r:gz")',
    'open(path)',
    'open(path, "rb")',
    'mode = "r" if text else "rb"\nopen(path, mode)',
    'path.open(encoding="ascii")',
    'Image.open(stream)',
    'import webbrowser\nwebbrowser.open(url)',
    'import os\nos.open(path, os.O_RDONLY | os.O_NOFOLLOW)',
    'import sqlite3\nsqlite3.connect(":memory:")',
    'import copy\ncopy.copy(value)',
    'value.copy()',
    'move(piece)',
    'import logging\nlogging.StreamHandler()',
    'import logging\nlogging.basicConfig(level=1)',
])
def test_inert_value_needs_no_owner(source):
    assert check.check_python(EXAMPLE, source) == set()


def platform_column(table, column, **change):
    copy = Base.metadata.tables[table].to_metadata(MetaData())
    if column is not None:
        copy.append_column(column)
    for name, nullable in change.items():
        copy.c[name].nullable = nullable
    return {**Base.metadata.tables, table: copy}


@pytest.mark.parametrize("table, column, change", [
    ("rate_limits", Column("workspace_id", String(36), ForeignKey("workspaces.id"), nullable=True), {}),
    ("rate_limits", Column("workspace_id", String(36), ForeignKey("workspaces.id"), nullable=False), {}),
    ("rate_limits", Column("workspace_id", String(36), nullable=True), {}),
    ("auth_login_events", Column("person_id", String(36), ForeignKey("people.id"), nullable=True), {}),
    ("identities", Column("department_id", String(36), ForeignKey("departments.id"), nullable=True), {}),
    ("identities", None, {"person_id": False}),
], ids=["nullable workspace", "workspace", "unlinked workspace key", "second person link",
        "identity department", "required identity person"])
def test_platform_table_never_links_to_tenant(table, column, change):
    with pytest.raises(ValueError, match="platform table links to tenant data"):
        check.check_tables(platform_column(table, column, **change), tenancy.TABLES)


def test_platform_table_keeps_plain_columns_and_identity_person():
    assert Base.metadata.tables["identities"].c.person_id.nullable
    check.check_tables(platform_column("rate_limits", Column("evidence_counter", Integer)), tenancy.TABLES)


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
