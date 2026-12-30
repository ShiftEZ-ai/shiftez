"""Real PostgreSQL logical backup and restore drill proof.

Exercises scripts/backup.py and scripts/restore_drill.py against real PostgreSQL 17
client utilities (pg_dump, pg_restore, psql) and disposable PostgreSQL databases:
two synthetic organisations, full table content reconciliation, schema invariants
(RLS, composite foreign keys, partial unique indexes, audit immutability triggers,
sequences), live API reads as normal users, and fail-closed refusal cases.
"""
from datetime import date
import hashlib
import importlib
import io
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import subprocess
import sys
import uuid
import zlib

from fastapi.testclient import TestClient
from PIL import Image
import pytest
from sqlalchemy import MetaData, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError, IntegrityError
import yaml

from apps.api import models as m
from apps.api.auth import PASSWORDS
from apps.api.db import bind_organisation, make_engine, transaction
from apps.api.main import create_app
from apps.api.schema import supported_revision
from apps.api.services.test_classification import write_classification
from apps.api.settings import Settings
from scripts import backup, manage, restore_drill
from .conftest import (
    Harness,
    ROLES,
    TEST_PASSWORD,
    disposable_postgres_url,
    postgres_database,
    seed_demo,
)
from .test_organisation_isolation import OTHER, second_organisation
from .test_postgres_roles import apply_grants

pytestmark = pytest.mark.postgres

REQUIRED_PG_MAJOR = 17
PG_TOOLS = ("pg_dump", "pg_restore", "psql")
DOCKER_PG_IMAGES = (
    "mirror.gcr.io/library/postgres:17",
    "postgres:17",
)
ROOT = Path(__file__).resolve().parents[1]
RLS_SLICE = importlib.import_module("migrations.versions.0170_published_rota_ownership")
RLS_TABLES = ("workspaces", "publications", "shifts", "assignments", "publication_people")
FEEDBACK_MESSAGE = "Synthetic backup restore screenshot report"
ROTA_START = "2026-10-05T08:00:00+00:00"
ROTA_END = "2026-10-05T12:00:00+00:00"


def _create_published_and_draft_rota(h, prefix: str, service: str, location: str, typ: str, people: list[str], name: str) -> dict:
    """Create one published rota and one draft rota with a shift for people[0]."""
    def make_draft(label: str):
        w = h.command(
            prefix + "coordinator",
            "workspace.create",
            {"name": name + label, "starts_on": "2026-10-04", "ends_on": "2026-10-11"},
        )["workspace"]
        return h.command(
            prefix + "coordinator",
            "shift.create",
            {
                "workspace_id": w["id"],
                "assignment_type_id": typ,
                "location_id": location,
                "service_ids": [service],
                "start": ROTA_START,
                "end": ROTA_END,
                "attributes": {},
                "participants": [{"person_id": people[0], "start": ROTA_START, "end": ROTA_END}],
                "override_reason": "Synthetic backup restore assignment",
            },
            revision=w["revision"],
        )["workspace"]

    published = make_draft(" published")
    reply = None
    for action, role in (("submit", "coordinator"), ("approve", "approver"), ("publish", "coordinator")):
        reply = h.command(
            prefix + role,
            "workspace." + action,
            {"reason": "Synthetic backup restore review"},
            published["id"],
            published["revision"],
        )
        published = reply["workspace"]
    draft = make_draft(" draft")
    return {"published": published["id"], "publication": reply["publication_id"], "draft": draft["id"]}


def _parse_pg_major(version_output: str) -> int | None:
    match = re.search(r"\b(\d+)(?:\.\d+)?\b", version_output)
    return int(match.group(1)) if match else None


def _tool_version(executable: str) -> tuple[int | None, str]:
    completed = subprocess.run([executable, "--version"], capture_output=True, text=True, check=False, timeout=30)
    output = (completed.stdout or completed.stderr).strip()
    if completed.returncode != 0:
        return None, output
    return _parse_pg_major(output), output


def _native_pg17_versions() -> dict[str, str] | None:
    versions = {}
    for tool in PG_TOOLS:
        path = shutil.which(tool)
        if not path:
            return None
        major, output = _tool_version(path)
        if major is None or major < REQUIRED_PG_MAJOR:
            return None
        versions[tool] = output
    return versions


def _install_docker_pg17_wrappers(bin_dir: Path) -> tuple[str, dict[str, str]] | None:
    docker = shutil.which("docker")
    if not docker:
        return None
    bin_dir.mkdir(parents=True, exist_ok=True)
    uid, gid = os.getuid(), os.getgid()
    for image in DOCKER_PG_IMAGES:
        inspect = subprocess.run(
            [docker, "image", "inspect", image],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        if inspect.returncode != 0:
            continue
        for tool in PG_TOOLS:
            wrapper = bin_dir / tool
            # Forward libpq PG* environment variables, mount PGPASSFILE and any existing file
            # arguments read-only at their exact paths, and execute the real postgres:17 binary.
            wrapper.write_text(
                f"""#!{sys.executable}
import os
from pathlib import Path
import sys

PG_VARS = (
    "PGHOST", "PGPORT", "PGUSER", "PGDATABASE", "PGPASSFILE",
    "PGCONNECT_TIMEOUT", "PGSSLMODE", "PGSSLROOTCERT", "PGSSLCERT",
    "PGSSLKEY", "PGOPTIONS",
)

cmd = [{docker!r}, "run", "--rm", "--network", "host", "--user", "{uid}:{gid}"]
mounted = set()
for var in PG_VARS:
    val = os.environ.get(var)
    if val:
        cmd.extend(["-e", f"{{var}}={{val}}"])
pgpass = os.environ.get("PGPASSFILE")
if pgpass and pgpass != os.devnull and Path(pgpass).is_file():
    resolved = str(Path(pgpass).resolve())
    cmd.extend(["-v", f"{{resolved}}:{{pgpass}}:ro"])
    mounted.add(pgpass)

args = sys.argv[1:]
for arg in args:
    if not arg.startswith("-") and arg not in mounted and Path(arg).is_file():
        resolved = str(Path(arg).resolve())
        cmd.extend(["-v", f"{{resolved}}:{{arg}}:ro"])
        mounted.add(arg)

cmd.extend([{image!r}, {tool!r}, *args])
os.execv({docker!r}, cmd)
""",
                encoding="utf-8",
            )
            wrapper.chmod(stat.S_IRWXU)
        versions = {}
        ok = True
        for tool in PG_TOOLS:
            major, output = _tool_version(str(bin_dir / tool))
            if major is None or major < REQUIRED_PG_MAJOR:
                ok = False
                break
            versions[tool] = output
        if ok:
            return image, versions
    return None


def _ensure_pg17_tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[str, dict[str, str]]:
    """Ensure real PostgreSQL >= 17 client tools are on PATH; fail clearly in CI, skip locally if absent."""
    native = _native_pg17_versions()
    if native is not None:
        return "native", native
    bin_dir = tmp_path / "pg17-bin"
    docker_tools = _install_docker_pg17_wrappers(bin_dir)
    if docker_tools is not None:
        image, docker_versions = docker_tools
        monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
        return f"docker:{image}", docker_versions
    in_ci = os.getenv("CI") == "true" or os.getenv("GITHUB_ACTIONS") == "true"
    images = ", ".join(DOCKER_PG_IMAGES)
    message = (
        f"PostgreSQL >= {REQUIRED_PG_MAJOR} client tools ({', '.join(PG_TOOLS)}) are required "
        f"for the real backup/restore proof (neither native >= {REQUIRED_PG_MAJOR} tools nor "
        f"docker images {images} were found)."
    )
    if in_ci:
        pytest.fail(message)
    pytest.skip(message)


def _synthetic_png(colour=(34, 85, 136, 255)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", (8, 8), colour).save(buf, format="PNG")
    return buf.getvalue()


def _table_inventory(engine) -> list[tuple[str, str]]:
    with engine.connect() as db:
        rows = db.execute(
            text(
                "SELECT table_schema, table_name FROM information_schema.tables "
                "WHERE table_schema NOT IN ('pg_catalog', 'information_schema') "
                "ORDER BY table_schema, table_name"
            )
        ).all()
    return [(r[0], r[1]) for r in rows]


def _dump_all_tables(engine) -> dict[str, list[dict]]:
    meta = MetaData()
    meta.reflect(bind=engine)
    out = {}
    with engine.connect() as db:
        for name in sorted(meta.tables):
            table = meta.tables[name]
            order_cols = list(table.primary_key.columns) or list(table.columns)
            rows = db.execute(select(table).order_by(*order_cols)).mappings().all()
            out[name] = [dict(row) for row in rows]
    return out


def _normalize_pg_indexdef(defn: str) -> str:
    """Normalize PostgreSQL's equivalent pg_get_indexdef array-cast deparsing across dump/restore."""
    return re.sub(
        r"ARRAY\[((?:\('[^']*'::character varying\)::text(?:, )?)+)\]",
        lambda m: "(ARRAY[" + re.sub(r"\(('[^']*'::character varying)\)::text", r"\1", m.group(1)) + "])::text[]",
        defn,
    )


def _normalize_pg_policy_expr(expr: str | None) -> str | None:
    """Normalize equivalent PostgreSQL policy deparsing of array literals.

    pg_get_expr may retain redundant parentheses around individual ARRAY
    elements after pg_dump/pg_restore. They do not change the policy predicate,
    so compare the canonical expression while preserving all operators and casts.
    """
    if expr is None:
        return None

    def matching_close(text: str, start: int, opening: str, closing: str) -> int | None:
        depth = 0
        quoted = False
        i = start
        while i < len(text):
            char = text[i]
            if char == "'":
                if quoted and i + 1 < len(text) and text[i + 1] == "'":
                    i += 2
                    continue
                quoted = not quoted
            elif not quoted:
                if char == opening:
                    depth += 1
                elif char == closing:
                    depth -= 1
                    if depth == 0:
                        return i
            i += 1
        return None

    def strip_outer_parentheses(value: str) -> str:
        left = len(value) - len(value.lstrip())
        right = len(value.rstrip())
        if left >= right or value[left] != "(":
            return value
        close = matching_close(value, left, "(", ")")
        if close != right - 1:
            return value
        return value[:left] + value[left + 1:close] + value[close + 1:]

    def normalize_array_body(body: str) -> str:
        parts = []
        start = 0
        parens = brackets = 0
        quoted = False
        i = 0
        while i < len(body):
            char = body[i]
            if char == "'":
                if quoted and i + 1 < len(body) and body[i + 1] == "'":
                    i += 2
                    continue
                quoted = not quoted
            elif not quoted:
                if char == "(":
                    parens += 1
                elif char == ")":
                    parens -= 1
                elif char == "[":
                    brackets += 1
                elif char == "]":
                    brackets -= 1
                elif char == "," and parens == 0 and brackets == 0:
                    parts.append(strip_outer_parentheses(body[start:i]))
                    start = i + 1
            i += 1
        parts.append(strip_outer_parentheses(body[start:]))
        return ",".join(parts)

    pieces = []
    start = 0
    while start < len(expr):
        array_start = expr.find("ARRAY[", start)
        if array_start < 0:
            pieces.append(expr[start:])
            break
        pieces.append(expr[start:array_start])
        close = matching_close(expr, array_start + 5, "[", "]")
        if close is None:
            pieces.append(expr[array_start:])
            break
        body = _normalize_pg_policy_expr(expr[array_start + 6:close])
        pieces.append(f"ARRAY[{normalize_array_body(body)}]")
        start = close + 1
    return "".join(pieces)


def test_policy_expression_normalization_accepts_parenthesized_array_elements():
    plain = ("setting_key = ANY (ARRAY['timezone'::character varying, "
             "'default_timezone'::character varying])")
    restored = ("setting_key = ANY (ARRAY[('timezone'::character varying), "
                "('default_timezone'::character varying)])")
    assert _normalize_pg_policy_expr(restored) == _normalize_pg_policy_expr(plain)


def test_policy_expression_normalization_handles_adversarial_cast_chain():
    expression = "ARRAY[(" + "'timezone'" + "::" * 2000 + "text)]"
    expected = "ARRAY[" + "'timezone'" + "::" * 2000 + "text]"
    assert _normalize_pg_policy_expr(expression) == expected


def _catalog_snapshot(engine) -> dict:
    with engine.connect() as db:
        rls_flags = {
            row[0]: (bool(row[1]), bool(row[2]))
            for row in db.execute(
                text(
                    "SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity "
                    "FROM pg_class c "
                    "JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE n.nspname = current_schema() AND c.relkind = 'r' "
                    "ORDER BY c.relname"
                )
            ).all()
        }
        policies = sorted(
            (row[0], row[1], row[2], row[3], row[4],
             _normalize_pg_policy_expr(row[5]), _normalize_pg_policy_expr(row[6]))
            for row in db.execute(
                text(
                    "SELECT tablename, policyname, permissive, array_to_string(roles, ','), cmd, qual, with_check "
                    "FROM pg_policies WHERE schemaname = current_schema() "
                    "ORDER BY tablename, policyname"
                )
            ).all()
        )
        composite_fks = sorted(
            tuple(row)
            for row in db.execute(
                text(
                    "SELECT c.relname, con.conname, pg_get_constraintdef(con.oid) "
                    "FROM pg_constraint con "
                    "JOIN pg_class c ON c.oid = con.conrelid "
                    "JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE n.nspname = current_schema() "
                    "  AND con.contype = 'f' "
                    "  AND array_length(con.conkey, 1) > 1 "
                    "ORDER BY c.relname, con.conname"
                )
            ).all()
        )
        partial_unique_indexes = sorted(
            (row[0], row[1], _normalize_pg_indexdef(row[2]))
            for row in db.execute(
                text(
                    "SELECT tbl.relname, idx.relname, pg_get_indexdef(i.indexrelid) "
                    "FROM pg_index i "
                    "JOIN pg_class idx ON idx.oid = i.indexrelid "
                    "JOIN pg_class tbl ON tbl.oid = i.indrelid "
                    "JOIN pg_namespace n ON n.oid = idx.relnamespace "
                    "WHERE n.nspname = current_schema() "
                    "  AND i.indisunique "
                    "  AND i.indpred IS NOT NULL "
                    "ORDER BY tbl.relname, idx.relname"
                )
            ).all()
        )
        triggers = sorted(
            tuple(row)
            for row in db.execute(
                text(
                    "SELECT c.relname, t.tgname, pg_get_triggerdef(t.oid) "
                    "FROM pg_trigger t "
                    "JOIN pg_class c ON c.oid = t.tgrelid "
                    "JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE n.nspname = current_schema() AND NOT t.tgisinternal "
                    "ORDER BY c.relname, t.tgname"
                )
            ).all()
        )
        seq_names = list(
            db.scalars(
                text(
                    "SELECT sequencename FROM pg_sequences "
                    "WHERE schemaname = current_schema() ORDER BY sequencename"
                )
            )
        )
        sequences = {}
        preparer = engine.dialect.identifier_preparer
        for seq_name in seq_names:
            quoted = preparer.quote_identifier(seq_name)
            last_value, is_called = db.execute(text(f"SELECT last_value, is_called FROM {quoted}")).one()
            sequences[seq_name] = (last_value, bool(is_called))
    return {
        "rls_flags": rls_flags,
        "policies": policies,
        "composite_fks": composite_fks,
        "partial_unique_indexes": partial_unique_indexes,
        "triggers": triggers,
        "sequences": sequences,
    }


def _seed_two_organisations(source_url: str) -> dict:
    """Seed two synthetic organisations with people, rules, published rotas, drafts,
    leave, audit rows, uploaded files, classifications, and active RLS."""
    manage.migrate(source_url)
    engine = make_engine(source_url)
    try:
        with transaction(engine, write=True) as db:
            seed = seed_demo(db, {role: TEST_PASSWORD for role in ROLES})
            other = second_organisation(db, PASSWORDS.hash(TEST_PASSWORD))
    finally:
        engine.dispose()

    h = Harness(source_url, seed)
    try:
        h.seed["identities"].update(other["identities"])

        # Make org 2's people eligible to publish rotas just like org 1's people.
        other_category = h.configure(
            "categories",
            {"name": "Second organisation staff", "description": "Synthetic", "starts_on": "2020-01-01"},
            role=OTHER + "admin",
        )["record"]
        with transaction(h.app.state.engine, write=True) as db:
            for person_id in other["people"]:
                db.add(
                    m.Membership(
                        person_id=person_id,
                        category_id=other_category["id"],
                        department_id=other["department_id"],
                        starts_on=date(2020, 1, 1),
                    )
                )
                db.add(
                    m.Eligibility(
                        person_id=person_id,
                        service_id=other["service"],
                        department_id=other["department_id"],
                        starts_on=date(2020, 1, 1),
                    )
                )

        # Rules in both organisations.
        org1_rule = h.policy({"kind": "min_rest", "hours": 11}, {"person_id": seed["people"][0]})
        org2_proposal = h.command(
            OTHER + "coordinator",
            "policy.create",
            {
                "name": "Synthetic second org rule",
                "owner": "Second org policy owner",
                "source": "Synthetic backup restore fixture",
                "starts_on": "2020-01-01",
                "definition": {
                    "rule": {"kind": "min_rest", "hours": 12},
                    "scope": {"person_id": other["people"][0]},
                    "severity": "mandatory",
                    "exception_allowed": False,
                    "workspace_id": None,
                },
            },
        )["record"]
        org2_rule = h.command(
            OTHER + "approver",
            "policy.activate",
            {"reason": "Synthetic backup restore fixture review"},
            org2_proposal["id"],
            org2_proposal["revision"],
        )["record"]

        # Published rota + draft in both organisations.
        first_rota = _create_published_and_draft_rota(
            h, "", seed["services"][0], seed["locations"][0], seed["type"], seed["people"], "First org backup"
        )
        second_rota = _create_published_and_draft_rota(
            h, OTHER, other["service"], other["location"], other["type"], other["people"], "Second org backup"
        )

        # Leave requests + recorded leave in both organisations.
        h.command(
            "staff",
            "request.create",
            {
                "person_id": seed["people"][0],
                "kind": "leave",
                "start": "2026-10-07T00:00:00+00:00",
                "end": "2026-10-07T23:59:00+00:00",
                "private_reason": "Synthetic first-org leave request",
            },
        )
        h.command(
            OTHER + "staff",
            "request.create",
            {
                "person_id": other["people"][0],
                "kind": "leave",
                "start": "2026-10-08T00:00:00+00:00",
                "end": "2026-10-08T23:59:00+00:00",
                "private_reason": "Synthetic second-org leave request",
            },
        )

        # Uploaded file: branding PNG uploaded through the API and published, plus feedback screenshot bytes.
        png_bytes = _synthetic_png()
        upload_resp = h.client("operator").post(
            "/api/admin/branding/images",
            content=png_bytes,
            headers={"Content-Type": "image/png"},
        )
        assert upload_resp.status_code == 200, upload_resp.text
        uploaded_image = upload_resp.json()
        h.command(
            "operator",
            "branding.update",
            {
                "app_name": "Synthetic Backup App",
                "institution_name": "Synthetic Institute",
                "emblem_image_id": uploaded_image["image_id"],
                "theme_color": "#225588",
                "reason": "Publish synthetic uploaded emblem for backup restore proof",
            },
            revision=1,
        )
        stored_image_resp = h.client("staff").get(f"/api/branding/images/{uploaded_image['image_id']}")
        assert stored_image_resp.status_code == 200
        stored_image_bytes = stored_image_resp.content

        feedback_png = _synthetic_png((180, 60, 40, 255))
        with transaction(h.app.state.engine, write=True) as db:
            db.add(
                m.FeedbackReport(
                    department_id=seed["department_id"],
                    reporter_identity_id=seed["identities"]["staff"],
                    reporter_person_id=seed["people"][0],
                    kind="problem",
                    message=FEEDBACK_MESSAGE,
                    route="#/home",
                    environment="dev",
                    viewport={"w": 1280, "h": 800},
                    fingerprint=hashlib.sha256(b"synthetic-backup-report").hexdigest(),
                    screenshot=feedback_png,
                    screenshot_media_type="image/png",
                )
            )
            # An unused OIDC flow so restore() must mark it used=true.
            db.add(
                m.OIDCFlow(
                    state_hash=hashlib.sha256(b"synthetic-state").hexdigest(),
                    browser_hash=hashlib.sha256(b"synthetic-browser").hexdigest(),
                    nonce="synthetic-nonce",
                    verifier="synthetic-verifier",
                    used=False,
                    force_login=False,
                    remember_me=False,
                    config_revision=1,
                    expires_at=m.now(),
                )
            )
            # PersonTestClassification rows in both organisations (tests composite FK + forced RLS).
            bind_organisation(db, seed["organisation_id"])
            write_classification(db, db.get(m.Person, seed["people"][0]), True, organisation_id=seed["organisation_id"])
        with transaction(h.app.state.engine, write=True) as db:
            bind_organisation(db, other["organisation_id"])
            write_classification(
                db, db.get(m.Person, other["people"][0]), True, organisation_id=other["organisation_id"]
            )

        # Enable and force RLS on the published-rota slice as well, so pg_dump/pg_restore must preserve it.
        with h.app.state.engine.begin() as db:
            for table in RLS_SLICE.TABLES:
                db.exec_driver_sql(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
                db.exec_driver_sql(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")

        # Keep an active staff session cookie from before the backup to verify restore revokes it.
        pre_backup_staff_cookies = dict(h.client("staff").cookies)
        return {
            "org1": {
                "organisation_id": seed["organisation_id"],
                "department_id": seed["department_id"],
                "people": seed["people"],
                "rule_id": org1_rule["id"],
                "rota": first_rota,
            },
            "org2": {
                "organisation_id": other["organisation_id"],
                "department_id": other["department_id"],
                "people": other["people"],
                "rule_id": org2_rule["id"],
                "rota": second_rota,
            },
            "uploaded_image_id": uploaded_image["image_id"],
            "uploaded_image_bytes": stored_image_bytes,
            "pre_backup_staff_cookies": pre_backup_staff_cookies,
            "staff_identity_id": seed["identities"]["staff"],
        }
    finally:
        for client in h.clients.values():
            client.close()
        h.app.state.engine.dispose()


def _create_runtime_roles(owner_engine, target_url: str):
    """Create temporary non-owner API and worker roles on a disposable restored DB."""
    if os.getenv("ROTA_ALLOW_TEST_ROLES") != "yes":
        pytest.fail("ROTA_ALLOW_TEST_ROLES=yes is required to verify RLS under non-owner runtime roles")
    role_name = "rota_rt_" + uuid.uuid4().hex
    worker_name = role_name + "_worker"
    password = secrets.token_hex(32)
    worker_password = secrets.token_hex(32)
    with owner_engine.begin() as db:
        for name, secret in ((role_name, password), (worker_name, worker_password)):
            db.execute(
                text(
                    f"CREATE ROLE {name} NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE "
                    "NOINHERIT NOREPLICATION NOBYPASSRLS"
                )
            )
            db.execute(text("SELECT set_config('rota.test_role_password', :secret, true)"), {"secret": secret})
            db.execute(
                text(
                    "DO $$ BEGIN EXECUTE format('ALTER ROLE %I LOGIN PASSWORD %L', "
                    f"'{name}', current_setting('rota.test_role_password')); END $$"
                )
            )
    apply_grants(owner_engine, "public", role_name, worker_role=worker_name)
    api_url = make_url(target_url).set(username=role_name, password=password).render_as_string(hide_password=False)
    return role_name, worker_name, api_url


def _drop_runtime_roles(owner_engine, roles: tuple[str, ...]):
    for role in reversed(roles):
        with owner_engine.begin() as db:
            db.execute(text(f"DROP OWNED BY {role}"))
            db.execute(text(f"DROP ROLE {role}"))


def _assert_live_rls_separation(runtime_engine, seeded: dict):
    org1, org2 = seeded["org1"], seeded["org2"]
    with runtime_engine.connect() as db:
        assert not db.scalar(text("SELECT rolbypassrls OR rolsuper FROM pg_roles WHERE rolname = current_user"))

    # No organisation bound: sees zero rows in every RLS-enforced table.
    with transaction(runtime_engine) as db:
        assert db.scalar(text("SELECT count(*) FROM person_test_classifications")) == 0
        for table in RLS_TABLES:
            assert db.scalar(text(f"SELECT count(*) FROM {table}")) == 0

    # Bound to org 1: sees only org 1 rows, and cross-org insert is rejected by RLS (42501).
    with transaction(runtime_engine) as db:
        bind_organisation(db, org1["organisation_id"])
        visible_org1 = set(db.scalars(text("SELECT person_id FROM person_test_classifications")))
        assert org1["people"][0] in visible_org1
        assert visible_org1.issubset(set(org1["people"]))
        assert visible_org1.isdisjoint(set(org2["people"]))
        assert set(db.scalars(text("SELECT id FROM publications"))) == {org1["rota"]["publication"]}
        assert org2["rota"]["publication"] not in set(db.scalars(text("SELECT id FROM publications")))
        with pytest.raises(DBAPIError) as exc_info, db.begin_nested():
            db.execute(
                text("INSERT INTO person_test_classifications (organisation_id, person_id) VALUES (:org, :pid)"),
                {"org": org2["organisation_id"], "pid": org2["people"][1]},
            )
        assert exc_info.value.orig.sqlstate == "42501"

    # Bound to org 2: sees only org 2 rows, and cross-org insert is rejected by RLS (42501).
    with transaction(runtime_engine) as db:
        bind_organisation(db, org2["organisation_id"])
        assert set(db.scalars(text("SELECT person_id FROM person_test_classifications"))) == {org2["people"][0]}
        assert set(db.scalars(text("SELECT id FROM publications"))) == {org2["rota"]["publication"]}
        assert org1["rota"]["publication"] not in set(db.scalars(text("SELECT id FROM publications")))
        with pytest.raises(DBAPIError) as exc_info, db.begin_nested():
            db.execute(
                text("INSERT INTO person_test_classifications (organisation_id, person_id) VALUES (:org, :pid)"),
                {"org": org1["organisation_id"], "pid": org1["people"][1]},
            )
        assert exc_info.value.orig.sqlstate == "42501"


def _assert_live_schema_guards(restored_engine, seeded: dict):
    org1, org2 = seeded["org1"], seeded["org2"]

    # 1. Composite foreign key enforcement: org1 + org2's person_id violates (organisation_id, person_id) FK.
    with restored_engine.begin() as db:
        with pytest.raises(IntegrityError) as fk_exc, db.begin_nested():
            db.execute(
                text("INSERT INTO person_test_classifications (organisation_id, person_id) VALUES (:org, :pid)"),
                {"org": org1["organisation_id"], "pid": org2["people"][1]},
            )
        assert fk_exc.value.orig.sqlstate == "23503"

    # 2. Partial unique index enforcement: uq_table_view_defaults_department rejects duplicate NULL-owner rows.
    with restored_engine.begin() as db:
        with db.begin_nested() as outer:
            table_key = "synthetic_backup_partial_idx"
            for idx in range(2):
                params = {
                    "id": str(uuid.uuid4()),
                    "dept": org1["department_id"],
                    "key": table_key,
                }
                stmt = text(
                    "INSERT INTO table_view_defaults "
                    "(id, revision, created_at, department_id, owner_id, table_key, built_in, updated_at) "
                    "VALUES (:id, 1, now(), :dept, NULL, :key, false, now())"
                )
                if idx == 0:
                    db.execute(stmt, params)
                else:
                    with pytest.raises(IntegrityError) as uq_exc, db.begin_nested():
                        db.execute(stmt, params)
                    assert uq_exc.value.orig.sqlstate == "23505"
            outer.rollback()

    # 3. Audit immutability triggers: UPDATE and DELETE on audit_events must be rejected.
    with restored_engine.begin() as db:
        for stmt in ("UPDATE audit_events SET reason = 'tampered'", "DELETE FROM audit_events"):
            with pytest.raises(DBAPIError, match="immutable evidence"), db.begin_nested():
                db.execute(text(stmt))

    # 4. Sequences: inserting a new AuditEvent advances record_insertions_seq_seq past the pre-backup max.
    with restored_engine.begin() as db:
        max_seq = db.scalar(text("SELECT max(seq) FROM record_insertions"))
        assert max_seq is not None and max_seq > 0
        new_id = str(uuid.uuid4())
        with db.begin_nested() as sp:
            db.execute(
                text(
                    "INSERT INTO audit_events "
                    "(id, revision, created_at, department_id, actor_id, action, reason, detail, correlation_id) "
                    "VALUES (:id, 1, now(), :dept, :actor, 'test.sequence', 'Synthetic seq check', '{}', 'seq-check')"
                ),
                {"id": new_id, "dept": org1["department_id"], "actor": seeded["staff_identity_id"]},
            )
            new_seq = db.scalar(
                text(
                    "SELECT seq FROM record_insertions WHERE table_name = 'audit_events' AND record_id = :id"
                ),
                {"id": new_id},
            )
            assert new_seq is not None and new_seq > max_seq
            sp.rollback()


def _assert_api_reads_published_rota(api_url: str, seeded: dict):
    settings = Settings(environment="test", database_url=api_url)
    app = create_app(settings)
    try:
        # Pre-backup session must be rejected because restore() revoked all sessions.
        with TestClient(app, base_url=settings.public_origin) as stale:
            for name, val in seeded["pre_backup_staff_cookies"].items():
                stale.cookies.set(name, val)
            assert stale.get("/api/me").status_code == 401

        # Fresh normal-user sign-in for org 1 reads its published rota and uploaded branding image.
        with TestClient(app, base_url=settings.public_origin) as staff:
            staff.headers["origin"] = settings.public_origin
            login = staff.post("/auth/login", json={"username": "staff", "password": TEST_PASSWORD})
            assert login.status_code == 200, login.text
            cal = staff.get("/api/calendar", params={"start": "2026-10-04", "end": "2026-10-11"})
            assert cal.status_code == 200, cal.text
            duties = [ev for ev in cal.json()["events"] if ev["kind"] == "duty"]
            assert len(duties) == 1
            assert seeded["org2"]["rota"]["publication"] not in cal.text
            assert seeded["org2"]["people"][0] not in cal.text

            pubs = staff.get("/api/publications")
            assert pubs.status_code == 200, pubs.text
            pub_ids = {p["id"] for p in pubs.json()["publications"]}
            assert seeded["org1"]["rota"]["publication"] in pub_ids
            assert seeded["org2"]["rota"]["publication"] not in pub_ids

            img = staff.get(f"/api/branding/images/{seeded['uploaded_image_id']}")
            assert img.status_code == 200
            assert img.content == seeded["uploaded_image_bytes"]

        # Fresh normal-user sign-in for org 2 reads org 2's published rota only.
        with TestClient(app, base_url=settings.public_origin) as other_staff:
            other_staff.headers["origin"] = settings.public_origin
            login = other_staff.post("/auth/login", json={"username": OTHER + "staff", "password": TEST_PASSWORD})
            assert login.status_code == 200, login.text
            cal = other_staff.get("/api/calendar", params={"start": "2026-10-04", "end": "2026-10-11"})
            assert cal.status_code == 200, cal.text
            duties = [ev for ev in cal.json()["events"] if ev["kind"] == "duty"]
            assert len(duties) == 1
            assert seeded["org1"]["rota"]["publication"] not in cal.text
            assert seeded["org1"]["people"][0] not in cal.text
    finally:
        app.state.engine.dispose()


def _write_archive_copy(directory: Path, name: str, data: bytes, manifest_overrides: dict | None = None) -> Path:
    archive = directory / name
    archive.write_bytes(data)
    manifest = {
        "manifest_version": backup.SCHEMA,
        "kind": "postgresql-custom",
        "sha256": hashlib.sha256(data).hexdigest(),
        "bytes": len(data),
    }
    if manifest_overrides:
        manifest.update(manifest_overrides)
    archive.with_name(archive.name + ".manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return archive


def _damage_table_data(archive: bytes, marker: bytes) -> bytes:
    """Break the stored checksum of the one compressed table stream whose rows contain marker.

    An offset such as the middle of the file is no use here: most of a small archive is its table of
    contents, which has no checksum and holds text that pg_restore never runs (every DROP statement).
    """
    for found in re.finditer(re.escape(b"\x78\x9c"), archive):  # zlib header of pg_dump's default level
        stream = zlib.decompressobj()
        try:
            rows = stream.decompress(archive[found.start():])
        except zlib.error:
            continue
        if stream.eof and marker in rows:
            end = len(archive) - len(stream.unused_data)
            return archive[: end - 4] + bytes(byte ^ 0xFF for byte in archive[end - 4 : end]) + archive[end:]
    raise AssertionError("No compressed table data with the marker in this archive")


def _ci_workflow_postgres_images() -> set[str]:
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    images = set()
    for job in workflow["jobs"].values():
        image = ((job.get("services") or {}).get("postgres") or {}).get("image")
        if not image:
            continue
        match = re.search(r"'([^']*postgres:[^']+)'", image)
        images.add(match.group(1) if match else image)
    return images


def test_docker_pg_images_cover_ci_workflow_and_local_default():
    """Accepted Docker PG images must include every image ci.yml pulls plus local postgres:17."""
    ci_images = _ci_workflow_postgres_images()
    assert ci_images, "Expected at least one PostgreSQL service image in .github/workflows/ci.yml"
    assert ci_images <= set(DOCKER_PG_IMAGES)
    assert "postgres:17" in DOCKER_PG_IMAGES


@pytest.mark.parametrize("available_image", DOCKER_PG_IMAGES)
def test_ensure_pg17_tools_accepts_ci_mirror_and_local_postgres_images(tmp_path, monkeypatch, available_image):
    """Docker wrapper discovery accepts both the CI mirror image and local postgres:17."""
    fake_docker = tmp_path / "docker"
    fake_docker.write_text(
        f"""#!{sys.executable}
import sys

args = sys.argv[1:]
if args[:2] == ["image", "inspect"]:
    sys.exit(0 if args[2:] == [{available_image!r}] else 1)
if args[:1] == ["run"] and {available_image!r} in args:
    idx = args.index({available_image!r})
    tool = args[idx + 1]
    print(f"{{tool}} (PostgreSQL) 17.4")
    sys.exit(0)
sys.exit(1)
""",
        encoding="utf-8",
    )
    fake_docker.chmod(stat.S_IRWXU)
    monkeypatch.setattr(shutil, "which", lambda name: str(fake_docker) if name == "docker" else None)

    source, versions = _ensure_pg17_tools(tmp_path, monkeypatch)
    assert source == f"docker:{available_image}"
    assert set(versions) == set(PG_TOOLS)
    for tool in PG_TOOLS:
        assert versions[tool] == f"{tool} (PostgreSQL) 17.4"
        wrapper = tmp_path / "pg17-bin" / tool
        assert available_image in wrapper.read_text(encoding="utf-8")


def test_missing_pg17_tools_fails_in_ci_and_skips_locally(tmp_path, monkeypatch):
    """Missing PostgreSQL 17 client tools must fail clearly in CI and skip with a reason locally."""
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    monkeypatch.setenv("CI", "true")
    with pytest.raises(pytest.fail.Exception, match="PostgreSQL >= 17 client tools"):
        _ensure_pg17_tools(tmp_path, monkeypatch)

    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    with pytest.raises(pytest.skip.Exception, match="PostgreSQL >= 17 client tools"):
        _ensure_pg17_tools(tmp_path, monkeypatch)


def test_real_postgres_backup_restore_roundtrip_and_refusals(tmp_path, monkeypatch, capsys):
    """Prove real pg_dump -> pg_restore round-trip, full parity, live API reads, and refusals."""
    tool_source, versions = _ensure_pg17_tools(tmp_path, monkeypatch)
    base_url = disposable_postgres_url()

    with (
        postgres_database(base_url, "rota_test_" + uuid.uuid4().hex) as source_url,
        postgres_database(base_url, "rota_test_" + uuid.uuid4().hex) as target_url,
        postgres_database(base_url, "rota_test_" + uuid.uuid4().hex) as refusal_empty_url,
        postgres_database(base_url, "rota_test_" + uuid.uuid4().hex) as refusal_nonempty_url,
    ):
        seeded = _seed_two_organisations(source_url)

        # 1. Real pg_dump via scripts.backup.backup().
        archive = tmp_path / "shiftez-roundtrip.dump"
        manifest = backup.backup(source_url, archive)
        raw_archive = archive.read_bytes()
        assert raw_archive[:5] == b"PGDMP", "Expected a real PostgreSQL custom-format archive"
        assert manifest["kind"] == "postgresql-custom"
        assert manifest["sha256"] == backup.sha256(archive)

        # 2. Real pg_restore + inspection via scripts.restore_drill.drill().
        drill_result = restore_drill.drill(archive, target_url, source_url)
        assert drill_result["ok"] is True, drill_result
        assert drill_result["head_ok"] is True
        assert drill_result["tables_ok"] is True
        assert drill_result["missing_tables"] == []
        assert drill_result["migration_head"] == [supported_revision()]
        assert drill_result["sessions_revoked"] is True
        assert drill_result["archive_sha256"] == manifest["sha256"]

        # 3. Verify row counts, exact content per table, and PostgreSQL catalog invariants.
        source_engine = make_engine(source_url)
        restored_engine = make_engine(target_url)
        try:
            source_tables = _dump_all_tables(source_engine)
            restored_tables = _dump_all_tables(restored_engine)
            assert set(restored_tables) == set(source_tables)
            assert len(source_tables["organisations"]) == 2
            assert len(source_tables["publications"]) == 2
            assert len(source_tables["workspaces"]) == 4  # 2 published + 2 drafts
            assert len(source_tables["requests"]) >= 2
            assert len(source_tables["audit_events"]) > 0
            assert len(source_tables["branding_images"]) >= 1
            assert len(source_tables["feedback_reports"]) == 1
            assert any(not row["revoked"] for row in source_tables["sessions"])
            assert any(not row["used"] for row in source_tables["oidc_flows"])

            for table_name, source_rows in source_tables.items():
                restored_rows = restored_tables[table_name]
                assert len(restored_rows) == len(source_rows), f"Row count mismatch in {table_name}"
                if table_name == "sessions":
                    assert all(row["revoked"] is True for row in restored_rows)
                    strip = lambda rows: [{k: v for k, v in r.items() if k != "revoked"} for r in rows]
                    assert strip(restored_rows) == strip(source_rows)
                elif table_name == "oidc_flows":
                    assert all(row["used"] is True for row in restored_rows)
                    strip = lambda rows: [{k: v for k, v in r.items() if k != "used"} for r in rows]
                    assert strip(restored_rows) == strip(source_rows)
                else:
                    assert restored_rows == source_rows, f"Row content mismatch in {table_name}"

            source_catalog = _catalog_snapshot(source_engine)
            restored_catalog = _catalog_snapshot(restored_engine)

            assert source_catalog["rls_flags"]["person_test_classifications"] == (True, True)
            for table in RLS_SLICE.TABLES:
                assert source_catalog["rls_flags"][table] == (True, True)
            assert restored_catalog["rls_flags"] == source_catalog["rls_flags"]

            assert source_catalog["policies"], "Expected RLS policies in source schema"
            assert restored_catalog["policies"] == source_catalog["policies"]

            assert source_catalog["composite_fks"], "Expected composite foreign keys in source schema"
            assert restored_catalog["composite_fks"] == source_catalog["composite_fks"]

            assert source_catalog["partial_unique_indexes"], "Expected partial unique indexes in source schema"
            assert restored_catalog["partial_unique_indexes"] == source_catalog["partial_unique_indexes"]

            assert source_catalog["triggers"], "Expected triggers in source schema"
            assert restored_catalog["triggers"] == source_catalog["triggers"]

            assert source_catalog["sequences"], "Expected sequences in source schema"
            assert restored_catalog["sequences"] == source_catalog["sequences"]

            # 4. Live enforcement of composite FKs, partial unique indexes, audit triggers, and sequences.
            _assert_live_schema_guards(restored_engine, seeded)

            # 5. Live RLS separation and API read of published rotas under non-owner runtime role.
            role_name, worker_name, api_url = _create_runtime_roles(restored_engine, target_url)
            runtime_engine = make_engine(api_url)
            try:
                _assert_live_rls_separation(runtime_engine, seeded)
                _assert_api_reads_published_rota(api_url, seeded)
            finally:
                runtime_engine.dispose()
                _drop_runtime_roles(restored_engine, (role_name, worker_name))
        finally:
            source_engine.dispose()
            restored_engine.dispose()

        # 6. Refusals: truncated, tampered, wrong-version, and non-empty target are rejected and change nothing.
        refusal_dir = tmp_path / "refusals"
        refusal_dir.mkdir()
        empty_engine = make_engine(refusal_empty_url)
        nonempty_engine = make_engine(refusal_nonempty_url)
        try:
            assert _table_inventory(empty_engine) == []

            # Truncated archive: manifest checksum mismatch AND real pg_restore rejection on matching manifest.
            truncated_bytes = raw_archive[: max(64, len(raw_archive) // 2)]
            trunc_bad_sha = _write_archive_copy(
                refusal_dir, "truncated-sha.dump", truncated_bytes, {"sha256": manifest["sha256"]}
            )
            with pytest.raises(ValueError, match="checksum mismatch"):
                backup.restore(trunc_bad_sha, refusal_empty_url, trusted_source=True)
            assert _table_inventory(empty_engine) == []

            trunc_matching_sha = _write_archive_copy(refusal_dir, "truncated-pg.dump", truncated_bytes)
            with pytest.raises(subprocess.CalledProcessError):
                backup.restore(trunc_matching_sha, refusal_empty_url, trusted_source=True)
            assert _table_inventory(empty_engine) == []

            # Tampered table data: refused by the manifest, and by pg_restore itself on a matching manifest.
            tampered_data = _damage_table_data(raw_archive, FEEDBACK_MESSAGE.encode())
            tampered_bad_sha = _write_archive_copy(
                refusal_dir, "tampered-sha.dump", tampered_data, {"sha256": manifest["sha256"]}
            )
            with pytest.raises(ValueError, match="checksum mismatch"):
                backup.restore(tampered_bad_sha, refusal_empty_url, trusted_source=True)
            assert _table_inventory(empty_engine) == []

            tampered_matching_sha = _write_archive_copy(refusal_dir, "tampered-pg.dump", tampered_data)
            with pytest.raises(subprocess.CalledProcessError) as damaged:
                backup.restore(tampered_matching_sha, refusal_empty_url, trusted_source=True)
            assert b"could not uncompress data" in damaged.value.stderr
            assert _table_inventory(empty_engine) == []

            # pg_restore never reads this text, so only the manifest checksum can notice the damage.
            unread = b"DROP TABLE public.feedback_reports;"
            assert unread in raw_archive
            unread_bad_sha = _write_archive_copy(
                refusal_dir, "tampered-unread.dump", raw_archive.replace(unread, unread.lower()),
                {"sha256": manifest["sha256"]},
            )
            with pytest.raises(ValueError, match="checksum mismatch"):
                backup.restore(unread_bad_sha, refusal_empty_url, trusted_source=True)
            assert _table_inventory(empty_engine) == []

            # Wrong-version archive: bad manifest_version, wrong kind, and future PGDMP header format version.
            wrong_manifest_ver = _write_archive_copy(
                refusal_dir, "wrong-manifest-version.dump", raw_archive, {"manifest_version": backup.SCHEMA + 99}
            )
            with pytest.raises(ValueError, match="manifest version or checksum mismatch"):
                backup.restore(wrong_manifest_ver, refusal_empty_url, trusted_source=True)
            assert _table_inventory(empty_engine) == []

            wrong_kind = _write_archive_copy(
                refusal_dir, "wrong-kind.dump", raw_archive, {"kind": "sqlite"}
            )
            with pytest.raises(ValueError, match="Backup kind and target database do not match"):
                backup.restore(wrong_kind, refusal_empty_url, trusted_source=True)
            assert _table_inventory(empty_engine) == []

            future_pgdmp = bytearray(raw_archive)
            future_pgdmp[5] = 99  # PGDMP major archive format version byte
            wrong_pg_ver = _write_archive_copy(refusal_dir, "wrong-pgdmp-version.dump", bytes(future_pgdmp))
            with pytest.raises(subprocess.CalledProcessError):
                backup.restore(wrong_pg_ver, refusal_empty_url, trusted_source=True)
            assert _table_inventory(empty_engine) == []

            # Non-empty target database: rejected before pg_restore runs, existing table and row untouched.
            with nonempty_engine.begin() as db:
                db.execute(text("CREATE TABLE sentinel (id integer PRIMARY KEY, note text NOT NULL)"))
                db.execute(text("INSERT INTO sentinel (id, note) VALUES (42, 'untouched')"))
            with pytest.raises(ValueError, match="Refusing to restore into a database containing tables"):
                backup.restore(archive, refusal_nonempty_url, trusted_source=True)
            assert _table_inventory(nonempty_engine) == [("public", "sentinel")]
            with nonempty_engine.connect() as db:
                assert db.execute(text("SELECT id, note FROM sentinel")).all() == [(42, "untouched")]
        finally:
            empty_engine.dispose()
            nonempty_engine.dispose()

        with capsys.disabled():
            print(
                f"\nPG17 backup/restore round-trip verified ({tool_source}; "
                f"{versions['pg_dump']}; {versions['pg_restore']}; "
                f"archive={len(raw_archive)}B sha256={manifest['sha256'][:12]} tables={len(source_tables)})",
                flush=True,
            )
