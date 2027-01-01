"""Protect active periods and issued person-time without changing historical dates."""
from bisect import bisect_left
from itertools import groupby
from operator import attrgetter

from alembic import op
import sqlalchemy as sa

revision = "0198_period_lanes"
down_revision = "0197_accounting_calendars"
branch_labels = depends_on = None
SAFETY_CLASS = "destructive"
DESTRUCTIVE_REVIEWED = (
    "Adds defaulted or nullable fields, backfills only new fields, and creates an empty tenant projection. "
    "Existing dates, references and publications are retained. New exclusions require btree_gist and restrict "
    "future writes. Recover by forward repair or restore a verified backup with its compatible image."
)

# Department IDs are global primary keys. A department determines exactly one organisation.
ACTIVE = (
    "archived_at IS NULL AND "
    "(status = 'published' OR (status IN ('draft', 'submitted', 'approved') AND lane = 'primary'))"
)
BLOCKING = "status = 'published' AND blocks_person_time"


def _ensure_btree_gist(db) -> str:
    query = sa.text("""
        SELECT n.nspname FROM pg_extension e
        JOIN pg_namespace n ON n.oid = e.extnamespace
        WHERE e.extname = 'btree_gist'
    """)
    schema = db.scalar(query)
    if schema is None:
        # Trusted extension. A restricted migrator can use a DBA-preinstalled copy.
        op.execute("CREATE EXTENSION IF NOT EXISTS btree_gist")
        schema = db.scalar(query)
    if not schema:
        raise RuntimeError("0198: btree_gist extension is not installed")
    return schema


def _backfill(db):
    # 0050 replacements shorten time in force without changing the original workspace or snapshot dates.
    db.execute(sa.text("""
        UPDATE workspaces SET published_until = p.effective_until FROM publications p
        WHERE p.workspace_id = workspaces.id AND p.effective_until IS NOT NULL
    """))
    # Pre-existing archived drafts and non-published amendments/replacements are alternatives until issued.
    db.execute(sa.text("""
        UPDATE workspaces SET lane = 'what_if'
        WHERE status IN ('draft', 'submitted', 'approved')
          AND (archived_at IS NOT NULL OR base_publication_id IS NOT NULL OR replaces_publication_id IS NOT NULL)
    """))
    # Prefer published periods, then newest unarchived non-published periods (insertion ordinal breaks clock ties).
    # Only retained intervals compete: a rejected bridge must not evict an adjacent older draft.
    rows = db.execute(sa.text("""
        SELECT w.department_id, w.id, w.starts_on, COALESCE(w.published_until, w.ends_on) AS stop, w.status
        FROM workspaces w LEFT JOIN record_insertions r ON r.table_name = 'workspaces' AND r.record_id = w.id
        WHERE w.archived_at IS NULL
          AND (w.status = 'published' OR (w.status IN ('draft', 'submitted', 'approved') AND w.lane = 'primary'))
        ORDER BY w.department_id,
                 CASE WHEN w.status = 'published' THEN 0 ELSE 1 END,
                 w.created_at DESC,
                 COALESCE(r.seq, 0) DESC,
                 w.id DESC
    """))
    demote = []
    for _, group in groupby(rows, attrgetter("department_id")):
        kept = []
        for row in group:
            at = bisect_left(kept, (row.starts_on,))
            if (at and kept[at - 1][1] > row.starts_on) or (at < len(kept) and kept[at][0] < row.stop):
                if row.status == "published":
                    raise RuntimeError("0198: overlapping published workspace periods in force")
                demote.append(row.id)
            else:
                kept.insert(at, (row.starts_on, row.stop))
    update = sa.text("UPDATE workspaces SET lane = 'what_if' WHERE id IN :ids").bindparams(
        sa.bindparam("ids", expanding=True))
    for offset in range(0, len(demote), 500):
        db.execute(update, {"ids": demote[offset:offset + 500]})


def _projection():
    op.create_table(
        "published_assignments",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("organisation_id", sa.String(36), sa.ForeignKey("organisations.id"), nullable=False),
        sa.Column("department_id", sa.String(36), nullable=False),
        sa.Column("publication_id", sa.String(36), nullable=False),
        sa.Column("workspace_id", sa.String(36)),
        sa.Column("assignment_id", sa.String(36), nullable=False),
        sa.Column("person_id", sa.String(36), nullable=False),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("blocks_person_time", sa.Boolean(create_constraint=True), nullable=False, server_default=sa.true()),
        sa.Column("status", sa.String(16), nullable=False, server_default="published"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["organisation_id", "department_id"], ["departments.organisation_id", "departments.id"]),
        sa.ForeignKeyConstraint(["department_id", "publication_id"], ["publications.department_id", "publications.id"]),
        sa.ForeignKeyConstraint(["department_id", "workspace_id"], ["workspaces.department_id", "workspaces.id"]),
        sa.ForeignKeyConstraint(["organisation_id", "person_id"], ["people.organisation_id", "people.id"]),
        sa.CheckConstraint("status IN ('published','superseded')", name="ck_published_assignments_status"),
        sa.CheckConstraint("ends_at > starts_at", name="ck_published_assignments_interval"),
    )
    op.create_index("ix_published_assignments_publication", "published_assignments", ["department_id", "publication_id"])
    op.create_index("ix_published_assignments_person", "published_assignments", ["organisation_id", "person_id", "starts_at"])


def _postgres(db, btree_gist_schema: str):
    schema = db.execute(sa.text("SELECT current_schema()")).scalar_one()
    if "$" in schema:
        raise RuntimeError("Schema dollar delimiters are unsupported")
    q = db.dialect.identifier_preparer.quote_identifier(schema)

    # Temporarily expose btree_gist's schema on the local search_path when creating GiST exclusions
    # so isolated-schema sessions succeed even when a DBA preinstalled btree_gist in public.
    on_path = db.scalar(sa.text("SELECT :schema = ANY(current_schemas(false))"), {"schema": btree_gist_schema})
    prev_search_path = None
    if not on_path:
        prev_search_path = db.scalar(sa.text("SELECT current_setting('search_path')"))
        ext_q = db.dialect.identifier_preparer.quote_identifier(btree_gist_schema)
        local_path = f"{prev_search_path}, {ext_q}" if prev_search_path else ext_q
        db.execute(sa.text("SELECT set_config('search_path', :path, true)"), {"path": local_path})
    op.execute(f"""
        ALTER TABLE {q}.workspaces ADD CONSTRAINT workspaces_period_overlap
        EXCLUDE USING gist (department_id WITH =, daterange(starts_on, COALESCE(published_until, ends_on), '[)') WITH &&)
        WHERE ({ACTIVE})
    """)
    op.execute(f"""
        ALTER TABLE {q}.published_assignments ADD CONSTRAINT published_assignments_overlap
        EXCLUDE USING gist (organisation_id WITH =, person_id WITH =, tstzrange(starts_at, ends_at, '[)') WITH &&)
        WHERE ({BLOCKING})
    """)
    if not on_path:
        db.execute(sa.text("SELECT set_config('search_path', :path, true)"), {"path": prev_search_path})

    op.execute("""
        CREATE FUNCTION :schema.rota_period_end() RETURNS trigger
        LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            UPDATE :schema.workspaces SET published_until = NEW.effective_until WHERE id = NEW.workspace_id;
            RETURN NEW;
        END $$
    """.replace(":schema", q))
    op.execute(f"""CREATE TRIGGER publication_period_end AFTER INSERT OR UPDATE OF effective_until ON {q}.publications
                  FOR EACH ROW WHEN (NEW.effective_until IS NOT NULL) EXECUTE FUNCTION {q}.rota_period_end()""")
    op.execute("""
        CREATE FUNCTION :schema.rota_check_period_end() RETURNS trigger
        LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            IF NEW.published_until IS NOT NULL THEN
                IF NOT EXISTS (
                    SELECT 1 FROM :schema.publications WHERE workspace_id = NEW.id AND effective_until = NEW.published_until
                ) THEN
                    RAISE EXCEPTION 'invalid published end' USING ERRCODE = '23514';
                END IF;
            ELSIF EXISTS (
                SELECT 1 FROM :schema.publications WHERE workspace_id = NEW.id AND effective_until IS NOT NULL
            ) THEN
                RAISE EXCEPTION 'invalid published end' USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END $$
    """.replace(":schema", q))
    op.execute(f"""CREATE TRIGGER check_period_end BEFORE INSERT OR UPDATE OF published_until, id ON {q}.workspaces
                  FOR EACH ROW EXECUTE FUNCTION {q}.rota_check_period_end()""")
    op.execute(f"""CREATE POLICY organisation_owner ON {q}.published_assignments FOR ALL
                  USING (organisation_id = current_setting('rota.organisation_id', true))
                  WITH CHECK (organisation_id = current_setting('rota.organisation_id', true))""")
    op.execute(f"ALTER TABLE {q}.published_assignments ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {q}.published_assignments FORCE ROW LEVEL SECURITY")
    # The standard infra/database-roles.sql grants also cover roles provisioned after migration.
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'rota_app') THEN
            GRANT SELECT, INSERT, UPDATE, DELETE ON :schema.published_assignments TO rota_app;
        END IF;
        IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'rota_worker') THEN
            GRANT SELECT, INSERT, UPDATE, DELETE ON :schema.published_assignments TO rota_worker;
        END IF;
    END $$""".replace(":schema", q))


def _sqlite():
    def trigger(name, table, body, *, timing="AFTER"):
        for event in ("INSERT", "UPDATE"):
            op.execute(f"CREATE TRIGGER {name}_{event.lower()} {timing} {event} ON {table} {body}")

    trigger("publication_period_end", "publications", """
            WHEN NEW.effective_until IS NOT NULL BEGIN
                UPDATE workspaces SET published_until = NEW.effective_until WHERE id = NEW.workspace_id;
            END""")
    trigger("check_period_end", "workspaces", """
            WHEN (NEW.published_until IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM publications WHERE workspace_id = NEW.id AND effective_until = NEW.published_until
            )) OR (NEW.published_until IS NULL AND EXISTS (
                SELECT 1 FROM publications WHERE workspace_id = NEW.id AND effective_until IS NOT NULL
            )) BEGIN SELECT RAISE(ABORT, 'invalid published end'); END""", timing="BEFORE")
    trigger("workspaces_period", "workspaces", """
            WHEN NEW.archived_at IS NULL AND (NEW.status = 'published' OR (NEW.status IN ('draft', 'submitted', 'approved') AND NEW.lane = 'primary'))
            AND EXISTS (SELECT 1 FROM workspaces WHERE department_id = NEW.department_id AND id <> NEW.id
                AND :active AND starts_on < COALESCE(NEW.published_until, NEW.ends_on)
                AND NEW.starts_on < COALESCE(published_until, ends_on))
            BEGIN SELECT RAISE(ABORT, 'workspaces_period_overlap'); END""".replace(":active", ACTIVE))
    trigger("published_assignments", "published_assignments", """
            WHEN NEW.status = 'published' AND NEW.blocks_person_time AND EXISTS (
                SELECT 1 FROM published_assignments WHERE organisation_id = NEW.organisation_id
                AND person_id = NEW.person_id AND id <> NEW.id AND :blocking
                AND starts_at < NEW.ends_at AND NEW.starts_at < ends_at)
            BEGIN SELECT RAISE(ABORT, 'published_assignments_overlap'); END""".replace(":blocking", BLOCKING))


def upgrade():
    db = op.get_bind()
    dialect = db.dialect.name
    btree_gist_schema = None
    if dialect == "postgresql":
        btree_gist_schema = _ensure_btree_gist(db)
    elif dialect != "sqlite":
        raise RuntimeError("Unsupported database dialect")
    # Inline checks avoid rebuilding SQLite tables and losing their evidence guards.
    op.execute("""ALTER TABLE departments ADD COLUMN publish_order_policy VARCHAR(24)
                  NOT NULL DEFAULT 'strict_chronological' CONSTRAINT ck_departments_publish_order_policy
                  CHECK (publish_order_policy IN ('strict_chronological','allow_with_warning'))""")
    op.execute("""ALTER TABLE workspaces ADD COLUMN lane VARCHAR(16) NOT NULL DEFAULT 'primary'
                  CONSTRAINT ck_workspaces_lane CHECK (lane IN ('primary','what_if'))""")
    op.add_column("workspaces", sa.Column("context_deps", sa.JSON()))
    op.add_column("workspaces", sa.Column("context_stale", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("workspaces", sa.Column("context_stale_reason", sa.Text()))
    op.add_column("workspaces", sa.Column("baseline_fingerprint", sa.Text()))
    op.add_column("workspaces", sa.Column("solver_contract_version", sa.Text()))
    op.add_column("workspaces", sa.Column("published_until", sa.Date()))
    _backfill(db)
    _projection()
    if dialect == "postgresql":
        _postgres(db, btree_gist_schema)
    else:
        _sqlite()


def downgrade():
    raise RuntimeError("Forward-only migration: retain period lanes and published assignments")
