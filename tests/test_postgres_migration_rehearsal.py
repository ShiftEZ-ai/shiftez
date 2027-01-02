"""Real PostgreSQL 17 production-mode live-head migration rehearsal.

Upgrades an isolated disposable PostgreSQL database to the pre-v0.1.8 live baseline
(`0183_releases_and_rollouts`), seeds representative synthetic rows across core tables,
and exercises the exact production deploy gate (`ROTA_ENV=production python scripts/manage.py
check-migrations` + `migrate`) through Alembic `head` so both the v0.1.8 billing/support
migrations and any future pending migrations are continuously rehearsed on PostgreSQL.

A second case starts at the later production schema `0198_audit_envelope`, with rows of two organisations in the tables
the next migrations alter.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
import os
from pathlib import Path
import secrets
import subprocess
import sys
import uuid

from alembic import command
from alembic.script import ScriptDirectory
import pytest
from sqlalchemy import MetaData, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError

from apps.api.db import make_engine
from migrations import safety
from scripts import manage
from .conftest import disposable_postgres_url, postgres_database
from .postgres_grants_support import apply_grants

pytestmark = [
    pytest.mark.integration,
    pytest.mark.postgres,
    pytest.mark.invariant(guards=("migrations/", "alembic.ini", "scripts/manage.py")),
]

ROOT = Path(__file__).resolve().parents[1]
BASELINE_REVISION = "0183_releases_and_rollouts"
BASELINE_DESTRUCTIVE_REVISIONS = (
    "0184_billing_invoices",
    "0185_support_grants",
    "0186_payment_provider",
)
CANARY_OMITTED_REVISION = "0185_support_grants"
SEEDED_TABLES = (
    "organisations",
    "departments",
    "billing_plans",
    "organisation_subscriptions",
    "identities",
    "sessions",
    "role_bindings",
)
NEW_TENANT_RLS_TABLES = (
    "billing_details",
    "billing_invoices",
    "billing_payments",
    "support_grants",
    "billing_checkouts",
)
LIVE_REVISION = "0198_audit_envelope"
LIVE_NEXT_REVISIONS = ["0199_hierarchical_settings", "0228_series_selection", "0200_training_years"]
LIVE_SEEDED_TABLES = (
    "organisations",
    "departments",
    "identities",
    "people",
    "programmes",
    "organisation_compliance_floors",
    "workspaces",
    "programme_memberships",
)
SEED_MOMENT = datetime(2026, 10, 3, 7, 0, tzinfo=timezone.utc)
SEED_DAY = date(2026, 10, 3)


def _production_env() -> dict[str, str]:
    """Build a production-shaped subprocess environment free of test-only flags."""
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("DATABASE_URL", "ROTA_", "TEST_POSTGRES_"))
    }
    env["ROTA_ENV"] = "production"
    return env


def _run_manage(action: str, db_url: str, *, confirm: str | None = None) -> subprocess.CompletedProcess[str]:
    cmd = [sys.executable, str(ROOT / "scripts/manage.py"), action, "--database-url", db_url]
    if confirm is not None:
        cmd.extend(["--confirm-destructive", confirm])
    return subprocess.run(
        cmd,
        cwd=ROOT,
        env=_production_env(),
        capture_output=True,
        text=True,
        timeout=60,
    )


def _alembic_heads(db_url: str) -> list[str]:
    engine = make_engine(db_url)
    try:
        with engine.connect() as db:
            return list(db.scalars(text("SELECT version_num FROM alembic_version ORDER BY version_num")))
    finally:
        engine.dispose()


def _snapshot_seeded_tables(engine, columns_by_table: dict[str, list[str]]) -> dict[str, list[dict]]:
    """Read pre-upgrade columns of every seeded table verbatim (bypassing RLS for full-table inspection)."""
    out: dict[str, list[dict]] = {}
    with engine.connect() as db:
        with db.begin():
            db.exec_driver_sql("SET TRANSACTION READ ONLY")
            db.exec_driver_sql("SET LOCAL row_security = off")
            preparer = engine.dialect.identifier_preparer
            for table_name, column_names in columns_by_table.items():
                quoted_table = preparer.quote_identifier(table_name)
                quoted_cols = ", ".join(preparer.quote_identifier(col) for col in column_names)
                rows = db.execute(
                    text(f"SELECT {quoted_cols} FROM {quoted_table} ORDER BY id")
                ).mappings().all()
                out[table_name] = [dict(row) for row in rows]
    return out


def _seed_baseline_rows(engine) -> tuple[dict[str, list[str]], dict[str, str]]:
    """Seed synthetic representative rows at revision 0183_releases_and_rollouts."""
    reflected = MetaData()
    reflected.reflect(bind=engine, only=SEEDED_TABLES)
    columns_by_table = {name: [col.name for col in reflected.tables[name].columns] for name in SEEDED_TABLES}

    org_active_id = str(uuid.uuid4())
    org_paused_id = str(uuid.uuid4())
    dept_active_id = str(uuid.uuid4())
    dept_paused_id = str(uuid.uuid4())
    plan_id = str(uuid.uuid4())
    sub_active_id = str(uuid.uuid4())
    sub_paused_id = str(uuid.uuid4())
    admin_identity_id = str(uuid.uuid4())
    billing_identity_id = str(uuid.uuid4())
    session_active_id = str(uuid.uuid4())
    session_revoked_id = str(uuid.uuid4())

    with engine.begin() as db:
        db.execute(
            reflected.tables["organisations"].insert(),
            [
                {
                    "id": org_active_id,
                    "revision": 1,
                    "created_at": SEED_MOMENT,
                    "name": "Synthetic Active Rehearsal Organisation",
                    "timezone": "UTC",
                    "week_start": 0,
                    "input_revision": 1,
                    "availability_revision": 1,
                    "share_people_between_departments": False,
                    "paused_at": None,
                    "paused_reason": None,
                },
                {
                    "id": org_paused_id,
                    "revision": 2,
                    "created_at": SEED_MOMENT,
                    "name": "Synthetic Paused Rehearsal Organisation",
                    "timezone": "Etc/GMT-2",
                    "week_start": 6,
                    "input_revision": 3,
                    "availability_revision": 2,
                    "share_people_between_departments": True,
                    "paused_at": SEED_MOMENT - timedelta(days=1),
                    "paused_reason": "Synthetic seasonal pause",
                },
            ],
        )
        db.execute(
            reflected.tables["departments"].insert(),
            [
                {
                    "id": dept_active_id,
                    "revision": 1,
                    "created_at": SEED_MOMENT,
                    "organisation_id": org_active_id,
                    "name": "Synthetic Active Department",
                },
                {
                    "id": dept_paused_id,
                    "revision": 1,
                    "created_at": SEED_MOMENT,
                    "organisation_id": org_paused_id,
                    "name": "Synthetic Paused Department",
                },
            ],
        )
        db.execute(
            reflected.tables["billing_plans"].insert(),
            {
                "id": plan_id,
                "revision": 1,
                "created_at": SEED_MOMENT,
                "name": "Synthetic Standard Plan",
                "description": "Synthetic plan for live-head migration rehearsal",
                "currency": "USD",
                "interval": "month",
                "price_minor": 4900,
                "person_price_minor": 500,
                "trial_days": 14,
                "limits": {"departments": 5},
                "available": True,
            },
        )
        # organisation_subscriptions has FORCE ROW LEVEL SECURITY since 0182_billing_plans.
        for org_id, sub_id, activated in (
            (org_active_id, sub_active_id, SEED_DAY),
            (org_paused_id, sub_paused_id, None),
        ):
            db.execute(text("SELECT set_config('rota.organisation_id', :org_id, true)"), {"org_id": org_id})
            db.execute(
                reflected.tables["organisation_subscriptions"].insert(),
                {
                    "id": sub_id,
                    "revision": 1,
                    "created_at": SEED_MOMENT,
                    "organisation_id": org_id,
                    "plan_id": plan_id,
                    "terms": {
                        "currency": "USD",
                        "interval": "month",
                        "price_minor": 4900,
                        "person_price_minor": 500,
                    },
                    "started_on": SEED_DAY,
                    "trial_ends_on": None if activated else SEED_DAY + timedelta(days=14),
                    "activated_on": activated,
                    "ends_on": None,
                },
            )
        db.execute(
            reflected.tables["identities"].insert(),
            [
                {
                    "id": admin_identity_id,
                    "revision": 1,
                    "created_at": SEED_MOMENT,
                    "issuer": "synthetic-rehearsal",
                    "subject": "rehearsal.admin",
                    "subject_normalized": "rehearsal.admin",
                    "display_name": "Synthetic Rehearsal Admin",
                    "disabled": False,
                },
                {
                    "id": billing_identity_id,
                    "revision": 1,
                    "created_at": SEED_MOMENT,
                    "issuer": "synthetic-rehearsal",
                    "subject": "rehearsal.billing",
                    "subject_normalized": "rehearsal.billing",
                    "display_name": "Synthetic Rehearsal Billing",
                    "disabled": False,
                },
            ],
        )
        db.execute(
            reflected.tables["sessions"].insert(),
            [
                {
                    "id": session_active_id,
                    "revision": 1,
                    "created_at": SEED_MOMENT,
                    "identity_id": admin_identity_id,
                    "department_id": dept_active_id,
                    "token_hash": "a" * 64,
                    "csrf_hash": "b" * 64,
                    "expires_at": SEED_MOMENT + timedelta(hours=8),
                    "revoked": False,
                    "last_active_at": SEED_MOMENT,
                    "auth_method": "password",
                },
                {
                    "id": session_revoked_id,
                    "revision": 1,
                    "created_at": SEED_MOMENT,
                    "identity_id": billing_identity_id,
                    "department_id": dept_paused_id,
                    "token_hash": "c" * 64,
                    "csrf_hash": "d" * 64,
                    "expires_at": SEED_MOMENT + timedelta(hours=2),
                    "revoked": True,
                    "last_active_at": SEED_MOMENT,
                    "auth_method": "oidc",
                },
            ],
        )
        db.execute(
            reflected.tables["role_bindings"].insert(),
            [
                {
                    "id": str(uuid.uuid4()),
                    "revision": 1,
                    "created_at": SEED_MOMENT,
                    "identity_id": admin_identity_id,
                    "department_id": dept_active_id,
                    "role": "admin",
                    "starts_on": SEED_DAY,
                    "ends_on": None,
                    "revoked": False,
                },
                {
                    "id": str(uuid.uuid4()),
                    "revision": 1,
                    "created_at": SEED_MOMENT,
                    "identity_id": billing_identity_id,
                    "department_id": dept_active_id,
                    "role": "billing",
                    "starts_on": SEED_DAY,
                    "ends_on": None,
                    "revoked": False,
                },
                {
                    "id": str(uuid.uuid4()),
                    "revision": 1,
                    "created_at": SEED_MOMENT,
                    "identity_id": admin_identity_id,
                    "department_id": dept_paused_id,
                    "role": "admin",
                    "starts_on": SEED_DAY,
                    "ends_on": None,
                    "revoked": False,
                },
            ],
        )

    return columns_by_table, {
        "org_active_id": org_active_id,
        "org_paused_id": org_paused_id,
        "sub_active_id": sub_active_id,
        "sub_paused_id": sub_paused_id,
        "session_active_id": session_active_id,
        "session_revoked_id": session_revoked_id,
    }


def test_postgres_production_live_head_migration_rehearsal():
    """Rehearse production check-migrations and migrate from 0183_releases_and_rollouts to head on real PG17."""
    base_url = disposable_postgres_url()
    with postgres_database(base_url, "rota_test_" + uuid.uuid4().hex) as db_url:
        cfg = manage.alembic_config(db_url)
        scripts = ScriptDirectory.from_config(cfg)
        heads = scripts.get_heads()
        assert len(heads) == 1, f"Expected a single migration head, found {heads}"
        head = heads[0]

        pending_revisions = list(reversed(list(scripts.iterate_revisions(head, BASELINE_REVISION))))
        pending_ids = [rev.revision for rev in pending_revisions]
        assert pending_ids, f"Expected pending revisions after {BASELINE_REVISION}"

        with safety.scan_cache():
            for rev in pending_revisions:
                assert not safety.declaration_errors(rev.path), f"{rev.revision}: {safety.declaration_errors(rev.path)}"
                assert not safety.unreviewed(rev.path), f"{rev.revision}: {safety.unreviewed(rev.path)}"
            expected_destructive = [
                rev.revision for rev in pending_revisions if safety.needs_confirmation(rev.path)
            ]

        assert [rev for rev in expected_destructive if rev in BASELINE_DESTRUCTIVE_REVISIONS] == list(
            BASELINE_DESTRUCTIVE_REVISIONS
        )
        assert CANARY_OMITTED_REVISION in expected_destructive

        # Provision the real prior production baseline and seed representative synthetic rows.
        command.upgrade(cfg, BASELINE_REVISION)
        assert _alembic_heads(db_url) == [BASELINE_REVISION]

        engine = make_engine(db_url)
        try:
            columns_by_table, ids = _seed_baseline_rows(engine)
            before_snapshot = _snapshot_seeded_tables(engine, columns_by_table)
            for table_name in SEEDED_TABLES:
                assert before_snapshot[table_name], f"Expected synthetic seeded rows in {table_name}"
        finally:
            engine.dispose()

        # Exercise the three read-only production preflight checks (a, b, c) concurrently against the seeded 0183 DB:
        # (a) no --confirm-destructive refuses and names every pending destructive revision;
        # (b) omitting one required destructive ID (canary) refuses and names that exact missing ID;
        # (c) exact pending destructive confirmation IDs pass with exit 0 without mutating alembic_version.
        partial_ids = [rev for rev in expected_destructive if rev != CANARY_OMITTED_REVISION]
        exact_confirm = ",".join(expected_destructive)
        with ThreadPoolExecutor(max_workers=3) as pool:
            fut_none = pool.submit(_run_manage, "check-migrations", db_url)
            fut_canary = pool.submit(_run_manage, "check-migrations", db_url, confirm=",".join(partial_ids))
            fut_ok = pool.submit(_run_manage, "check-migrations", db_url, confirm=exact_confirm)
            refused_all = fut_none.result()
            refused_canary = fut_canary.result()
            approved_check = fut_ok.result()

        assert refused_all.returncode != 0, refused_all.stdout + refused_all.stderr
        assert "--confirm-destructive" in refused_all.stderr
        for rev in expected_destructive:
            assert rev in refused_all.stderr, f"Missing destructive revision {rev} in refusal:\n{refused_all.stderr}"

        assert refused_canary.returncode != 0, refused_canary.stdout + refused_canary.stderr
        assert f"Refusing: [{CANARY_OMITTED_REVISION!r}]" in refused_canary.stderr
        assert f"--confirm-destructive {CANARY_OMITTED_REVISION}" in refused_canary.stderr

        assert approved_check.returncode == 0, approved_check.stdout + approved_check.stderr
        assert (
            f"Database head: {BASELINE_REVISION}; image head: {head}; pending: {len(pending_ids)}"
            in approved_check.stdout
        )
        assert _alembic_heads(db_url) == [BASELINE_REVISION]

        # (d) Production migrate upgrades cleanly to head, preserves seeded rows, enforces RLS, and is idempotent.
        migrated = _run_manage("migrate", db_url, confirm=exact_confirm)
        assert migrated.returncode == 0, migrated.stdout + migrated.stderr
        assert "Migrations are at head." in migrated.stdout
        assert _alembic_heads(db_url) == [head]

        engine = make_engine(db_url)
        try:
            after_snapshot = _snapshot_seeded_tables(engine, columns_by_table)
            assert after_snapshot == before_snapshot

            # Verify additive columns added in 0184..0186 defaulted safely on retained rows.
            with engine.connect() as db:
                with db.begin():
                    db.exec_driver_sql("SET TRANSACTION READ ONLY")
                    db.exec_driver_sql("SET LOCAL row_security = off")
                    sub_rows = {
                        row["id"]: (row["agreement"], row["invoiced_until"])
                        for row in db.execute(
                            text("SELECT id, agreement, invoiced_until FROM organisation_subscriptions")
                        ).mappings()
                    }
                    assert sub_rows == {
                        ids["sub_active_id"]: (0, None),
                        ids["sub_paused_id"]: (0, None),
                    }
                    session_grants = {
                        row["id"]: row["support_grant_id"]
                        for row in db.execute(text("SELECT id, support_grant_id FROM sessions")).mappings()
                    }
                    assert session_grants == {
                        ids["session_active_id"]: None,
                        ids["session_revoked_id"]: None,
                    }
                    org_pause_billed = {
                        row["id"]: row["pause_billed"]
                        for row in db.execute(text("SELECT id, pause_billed FROM organisations")).mappings()
                    }
                    assert org_pause_billed == {
                        ids["org_active_id"]: None,
                        ids["org_paused_id"]: None,
                    }

                # Verify PostgreSQL row-level security (enabled + forced + policy) on every new tenant-owned table.
                rls_rows = {
                    row[0]: (bool(row[1]), bool(row[2]))
                    for row in db.execute(
                        text(
                            "SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity "
                            "FROM pg_class c "
                            "JOIN pg_namespace n ON n.oid = c.relnamespace "
                            "WHERE n.nspname = current_schema() AND c.relkind = 'r'"
                        )
                    ).all()
                }
                for table_name in (*NEW_TENANT_RLS_TABLES, "organisation_subscriptions"):
                    assert rls_rows.get(table_name) == (True, True), (
                        f"Expected relrowsecurity=true and relforcerowsecurity=true on {table_name}, "
                        f"got {rls_rows.get(table_name)!r}"
                    )

                policy_tables = set(
                    db.scalars(
                        text(
                            "SELECT tablename FROM pg_policies "
                            "WHERE schemaname = current_schema() AND policyname = 'organisation_owner'"
                        )
                    )
                )
                assert set(NEW_TENANT_RLS_TABLES) <= policy_tables
        finally:
            engine.dispose()

        # Idempotency: a second production check-migrations needs no confirmation and reports pending: 0.
        idempotent_check = _run_manage("check-migrations", db_url)
        assert idempotent_check.returncode == 0, idempotent_check.stdout + idempotent_check.stderr
        assert f"Database head: {head}; image head: {head}; pending: 0" in idempotent_check.stdout


def _seed_live_rows(engine) -> tuple[dict[str, list[str]], list[dict[str, str]]]:
    """Seed two synthetic organisations at 0198, each with two rows in every table the next migrations alter."""
    reflected = MetaData()
    reflected.reflect(bind=engine, only=LIVE_SEEDED_TABLES)
    columns_by_table = {name: [col.name for col in reflected.tables[name].columns] for name in LIVE_SEEDED_TABLES}
    organisations = []
    with engine.begin() as db:
        def add(table: str, **values) -> str:
            row_id = str(uuid.uuid4())
            db.execute(reflected.tables[table].insert(), {"id": row_id, "revision": 1, "created_at": SEED_MOMENT, **values})
            return row_id

        for label in ("A", "B"):
            org = add("organisations", name=f"Synthetic Organisation {label}", timezone="UTC", week_start=0,
                      input_revision=1, availability_revision=1)
            # organisation_compliance_floors has FORCE ROW LEVEL SECURITY.
            db.execute(text("SELECT set_config('rota.organisation_id', :org, true)"), {"org": org})
            department = add("departments", organisation_id=org, name=f"Synthetic Department {label}")
            identity = add("identities", issuer="synthetic-rehearsal", subject=f"rehearsal.{label}",
                           display_name=f"Synthetic Planner {label}", disabled=False)
            programme = add("programmes", department_id=department, name=f"Synthetic Programme {label}",
                            description="Synthetic", active=True, starts_on=SEED_DAY)
            floors = [
                add("organisation_compliance_floors", organisation_id=org, name=f"Synthetic rest {hours}", kind="min_rest",
                    status=status, definition={"rule": {"kind": "min_rest", "hours": hours}}, starts_on=SEED_DAY,
                    proposed_by=identity, updated_at=SEED_MOMENT)
                for hours, status in ((11, "active"), (12, "proposed"))
            ]
            for number, status in enumerate(("draft", "submitted")):
                add("workspaces", department_id=department, name=f"Synthetic Rota {label}{number}", starts_on=SEED_DAY,
                    ends_on=SEED_DAY + timedelta(days=28), status=status, content_revision=number + 1,
                    created_by=identity, last_edited_by=identity, validation={"findings": [{"code": f"synthetic-{number}"}]})
                person = add("people", organisation_id=org, display_name=f"Synthetic Person {label}{number}", active=True)
                add("programme_memberships", department_id=department, person_id=person, programme_id=programme,
                    starts_on=SEED_DAY, ends_on=SEED_DAY + timedelta(days=365))
            organisations.append({"id": org, "floor": floors[0]})
    return columns_by_table, organisations


@contextmanager
def _runtime_engine(owner, db_url: str):
    """Sign in as a random API role holding exactly the grants in infra/database-roles.sql, and drop it afterwards."""
    if os.getenv("ROTA_ALLOW_TEST_ROLES") != "yes":
        pytest.fail("This rehearsal creates and drops two random PostgreSQL roles; set ROTA_ALLOW_TEST_ROLES=yes")
    role, password = "rota_rt_" + uuid.uuid4().hex, secrets.token_hex(32)
    roles = (role, role + "_worker")
    created = []
    engine = make_engine(make_url(db_url).set(username=role, password=password).render_as_string(hide_password=False))
    try:
        for name in roles:
            with owner.begin() as db:
                db.exec_driver_sql(f"CREATE ROLE {name} NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS")
            created.append(name)
        with owner.begin() as db:
            # As a parameter, so that no failure can print the password inside a statement.
            db.execute(text("SELECT set_config('rota.test_role_password', :secret, true)"), {"secret": password})
            db.execute(text(f"DO $$ BEGIN EXECUTE format('ALTER ROLE {role} LOGIN PASSWORD %L', "
                            "current_setting('rota.test_role_password')); END $$"))
        apply_grants(owner, "public", role)
        yield engine
    finally:
        engine.dispose()
        for name in created:
            with owner.begin() as db:
                db.exec_driver_sql(f"DROP OWNED BY {name}")
                db.exec_driver_sql(f"DROP ROLE {name}")


def _assert_settings_isolated(engine, first: dict[str, str], second: dict[str, str]) -> None:
    """Neither organisation reads, changes, removes or adds the other's hierarchical settings."""
    insert = text(
        "INSERT INTO hierarchical_settings (id, revision, created_at, updated_at, setting_key, value, organisation_id, "
        "scope_type, scope_id, compliance_floor_id) "
        "VALUES (:id, 1, now(), now(), :key, '\"UTC\"', :org, 'organisation', :org, :floor)"
    )

    def bind(db, org):
        db.execute(text("SELECT set_config('rota.organisation_id', :org, true)"), {"org": org["id"]})

    def values(org, *, key="timezone", floor=None):
        return {"id": str(uuid.uuid4()), "key": key, "org": org["id"], "floor": (floor or org)["floor"]}

    def refused(db, row) -> str:
        with pytest.raises(DBAPIError) as error, db.begin_nested():
            db.execute(insert, row)
        return error.value.orig.sqlstate

    with engine.connect() as db:
        assert not db.scalar(text("SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user"))
    for org in (first, second):
        with engine.begin() as db:
            bind(db, org)
            db.execute(insert, values(org))
    for org, other in ((first, second), (second, first)):
        with engine.begin() as db:
            bind(db, org)
            assert db.scalars(text("SELECT organisation_id FROM hierarchical_settings")).all() == [org["id"]]
            for statement in ("UPDATE hierarchical_settings SET revision = 9 WHERE organisation_id = :org",
                              "DELETE FROM hierarchical_settings WHERE organisation_id = :org"):
                assert db.execute(text(statement), {"org": other["id"]}).rowcount == 0
            assert refused(db, values(other, key="default_timezone")) == "42501"  # row-level security
            assert refused(db, values(org, key="default_timezone", floor=other)) == "23503"  # composite foreign key
    with engine.begin() as db:  # no organisation bound
        assert db.scalar(text("SELECT count(*) FROM hierarchical_settings")) == 0
    for org in (first, second):
        with engine.begin() as db:
            bind(db, org)
            assert db.execute(text("SELECT organisation_id, revision FROM hierarchical_settings")).all() == [(org["id"], 1)]


def test_postgres_upgrade_from_0198_keeps_rows_and_isolates_new_settings():
    """Upgrade production's 0198 schema, with rows in every altered table, to head in production mode."""
    with postgres_database(disposable_postgres_url(), "rota_test_" + uuid.uuid4().hex) as db_url:
        cfg = manage.alembic_config(db_url)
        scripts = ScriptDirectory.from_config(cfg)
        head, = scripts.get_heads()
        pending = list(reversed(list(scripts.iterate_revisions(head, LIVE_REVISION))))
        assert [rev.revision for rev in pending][:len(LIVE_NEXT_REVISIONS)] == LIVE_NEXT_REVISIONS
        with safety.scan_cache():
            confirm = ",".join(rev.revision for rev in pending if safety.needs_confirmation(rev.path))
        assert LIVE_NEXT_REVISIONS[0] in confirm.split(",")

        command.upgrade(cfg, LIVE_REVISION)
        engine = make_engine(db_url)
        try:
            columns_by_table, organisations = _seed_live_rows(engine)
            before = _snapshot_seeded_tables(engine, columns_by_table)
            assert {name: len(rows) for name, rows in before.items() if name in LIVE_SEEDED_TABLES[-3:]} == dict.fromkeys(
                LIVE_SEEDED_TABLES[-3:], 4)

            migrated = _run_manage("migrate", db_url, confirm=confirm)
            assert migrated.returncode == 0, migrated.stdout + migrated.stderr
            assert _alembic_heads(db_url) == [head]

            assert _snapshot_seeded_tables(engine, columns_by_table) == before
            with engine.connect() as db:
                assert db.scalars(text("SELECT series_selection FROM workspaces")).all() == [None] * 4
                assert db.scalars(text("SELECT training_years FROM programme_memberships")).all() == [[]] * 4
                assert db.execute(text("SELECT (SELECT count(*) FROM hierarchical_settings), "
                                       "(SELECT count(*) FROM installation_settings)")).one() == (0, 0)
                for table in ("hierarchical_settings", "installation_settings"):
                    assert db.execute(text("SELECT relrowsecurity, relforcerowsecurity FROM pg_class "
                                           "WHERE oid = to_regclass(:name)"), {"name": table}).one() == (True, True)

            with _runtime_engine(engine, db_url) as runtime:
                _assert_settings_isolated(runtime, *organisations)
        finally:
            engine.dispose()
