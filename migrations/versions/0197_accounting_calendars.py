"""Add organisation accounting calendars and effective-dated department overrides."""
from alembic import op
import sqlalchemy as sa

revision = "0197_accounting_calendars"
down_revision = "0196_capacity_slot_closures"
branch_labels = depends_on = None
SAFETY_CLASS = "destructive"
DESTRUCTIVE_REVIEWED = (
    "Creates only the empty accounting calendars table, its indexes, range guards and forced tenant policies. "
    "No existing rows change. Forward-only recovery retains all calendar revisions."
)

# Both guards run after the write, so NEW.id excludes exactly the row just written.
OVERLAP = """EXISTS (
    SELECT 1 FROM accounting_calendars c
    WHERE c.organisation_id = NEW.organisation_id
      AND COALESCE(c.department_id, '') = COALESCE(NEW.department_id, '')
      AND c.slug = NEW.slug AND c.id <> NEW.id
      AND (NEW.effective_to IS NULL OR c.effective_from < NEW.effective_to)
      AND (c.effective_to IS NULL OR NEW.effective_from < c.effective_to)
)"""


def upgrade():
    op.create_table(
        "accounting_calendars",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("organisation_id", sa.String(36), sa.ForeignKey("organisations.id"), nullable=False),
        sa.Column("department_id", sa.String(36)),
        sa.Column("slug", sa.String(80), nullable=False),
        sa.Column("label", sa.String(160), nullable=False),
        sa.Column("kind", sa.String(24), nullable=False),
        sa.Column("timezone", sa.String(80), nullable=False),
        sa.Column("week_start", sa.Integer(), nullable=False),
        sa.Column("planning_cadence", sa.String(24), nullable=False),
        sa.Column("cycle_days", sa.Integer()),
        sa.Column("anchor_on", sa.Date()),
        sa.Column("payroll_calendar_id", sa.String(36)),
        sa.Column("effective_from", sa.Date(), nullable=False),
        sa.Column("effective_to", sa.Date()),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_by", sa.String(36), sa.ForeignKey("identities.id"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_by", sa.String(36), sa.ForeignKey("identities.id"), nullable=False),
        sa.UniqueConstraint("organisation_id", "id", name="uq_accounting_calendars_org_id"),
        sa.ForeignKeyConstraint(["organisation_id", "department_id"],
                                ["departments.organisation_id", "departments.id"],
                                name="fk_accounting_calendars_department"),
        sa.ForeignKeyConstraint(["organisation_id", "payroll_calendar_id"],
                                ["accounting_calendars.organisation_id", "accounting_calendars.id"],
                                name="fk_accounting_calendars_payroll"),
        sa.CheckConstraint("length(trim(slug)) > 0 AND length(slug) <= 80", name="ck_accounting_calendars_slug"),
        sa.CheckConstraint("kind IN ('fixed_cycle','calendar_month','weekly')", name="ck_accounting_calendars_kind"),
        sa.CheckConstraint("week_start IN (0,1,2,3,4,5,6)", name="ck_accounting_calendars_week_start"),
        sa.CheckConstraint("planning_cadence IN ('calendar_month','28d_block','weekly','custom')",
                           name="ck_accounting_calendars_cadence"),
        sa.CheckConstraint("kind <> 'fixed_cycle' OR (cycle_days IS NOT NULL AND cycle_days > 0 "
                           "AND cycle_days = CAST(cycle_days AS INTEGER) AND anchor_on IS NOT NULL)",
                           name="ck_accounting_calendars_cycle"),
        sa.CheckConstraint("effective_to IS NULL OR effective_to > effective_from",
                           name="ck_accounting_calendars_interval"),
        sa.CheckConstraint("revision >= 1", name="ck_accounting_calendars_revision"),
    )
    op.create_index("ix_accounting_calendars_lookup", "accounting_calendars",
                    ["organisation_id", "department_id", "slug", "effective_from"])
    dialect = op.get_bind().dialect.name
    if dialect == "sqlite":
        for event in ("INSERT", "UPDATE"):
            op.execute(f"""CREATE TRIGGER accounting_calendars_range_{event.lower()}
                           AFTER {event} ON accounting_calendars WHEN {OVERLAP}
                           BEGIN SELECT RAISE(ABORT, 'overlapping accounting calendars'); END""")
    elif dialect == "postgresql":
        op.execute("""
            CREATE POLICY organisation_owner ON accounting_calendars AS PERMISSIVE FOR ALL
            USING (organisation_id = current_setting('rota.organisation_id', true))
            WITH CHECK (organisation_id = current_setting('rota.organisation_id', true))
        """)
        op.execute("ALTER TABLE accounting_calendars ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE accounting_calendars FORCE ROW LEVEL SECURITY")
        # No btree_gist dependency. Serialize only competing scopes, then take a fresh
        # snapshot for the check. A transaction-wide snapshot could miss a just-committed peer.
        op.execute(f"""
            CREATE FUNCTION rota_accounting_calendar_range() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                IF current_setting('transaction_isolation') IN ('repeatable read', 'serializable') THEN
                    RAISE EXCEPTION 'accounting calendar writes require read committed' USING ERRCODE = '0A000';
                END IF;
                PERFORM pg_advisory_xact_lock(hashtextextended(
                    json_build_array('accounting_calendars', NEW.organisation_id,
                                     COALESCE(NEW.department_id, ''), NEW.slug)::text, 0));
                IF {OVERLAP} THEN
                    RAISE EXCEPTION 'overlapping accounting calendars' USING ERRCODE = '23P01';
                END IF;
                RETURN NEW;
            END $$
        """)
        op.execute("""CREATE TRIGGER accounting_calendars_range
                      AFTER INSERT OR UPDATE OF organisation_id, department_id, slug, effective_from, effective_to
                      ON accounting_calendars FOR EACH ROW EXECUTE FUNCTION rota_accounting_calendar_range()""")
    else:
        raise RuntimeError("Unsupported database dialect")


def downgrade():
    raise RuntimeError("Forward-only migration: retain accounting calendars")
