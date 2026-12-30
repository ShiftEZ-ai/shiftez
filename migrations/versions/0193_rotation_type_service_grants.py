"""Add tenant-bound additive service grants for active rotation types."""
from alembic import op
import sqlalchemy as sa

revision = "0193_rotation_type_service_grants"
down_revision = "0192_eligibility_composite_scope"
branch_labels = depends_on = None
SAFETY_CLASS = "destructive"
DESTRUCTIVE_REVIEWED = ("Creates an empty tenant-bound rotation service grant table, adds lookup indexes and forced RLS, "
                        "and preserves all existing rows and columns. Forward-only recovery retains the new relation.")


def upgrade():
    # The existing scheduling catalogues are department-scoped.  These unique
    # keys make their department plus id usable as tenant-bound foreign keys.
    for table in ("rotation_types", "programmes", "services"):
        op.create_index(f"uq_{table}_department_id_id", table, ["department_id", "id"], unique=True)
    op.create_table(
        "rotation_type_service_grants",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("organisation_id", sa.String(36), nullable=False),
        sa.Column("department_id", sa.String(36), nullable=False),
        sa.Column("rotation_type_id", sa.String(36), nullable=False),
        sa.Column("programme_id", sa.String(36), nullable=True),
        sa.Column("service_id", sa.String(36), nullable=False),
        sa.Column("duty_type_ids", sa.JSON(), nullable=False, server_default="[]"),
        sa.Column("duty_mode", sa.String(16), nullable=False, server_default="any"),
        sa.ForeignKeyConstraint(["organisation_id"], ["organisations.id"]),
        sa.ForeignKeyConstraint(["organisation_id", "department_id"],
                                ["departments.organisation_id", "departments.id"],
                                name="fk_rotation_type_service_grants_department"),
        sa.ForeignKeyConstraint(["department_id", "rotation_type_id"],
                                ["rotation_types.department_id", "rotation_types.id"],
                                name="fk_rotation_type_service_grants_rotation_type"),
        sa.ForeignKeyConstraint(["department_id", "programme_id"],
                                ["programmes.department_id", "programmes.id"],
                                name="fk_rotation_type_service_grants_programme"),
        sa.ForeignKeyConstraint(["department_id", "service_id"],
                                ["services.department_id", "services.id"],
                                name="fk_rotation_type_service_grants_service"),
        sa.UniqueConstraint("organisation_id", "id", name="uq_rotation_type_service_grants_organisation_id_id"),
        sa.CheckConstraint("duty_mode IN ('any','regular','overtime')",
                           name="ck_rotation_type_service_grants_duty_mode"),
    )
    op.create_index("ix_rotation_type_service_grants_lookup", "rotation_type_service_grants",
                    ["organisation_id", "department_id", "rotation_type_id", "programme_id", "service_id"])
    op.create_index("ix_rotation_type_service_grants_department_id", "rotation_type_service_grants", ["department_id"])
    if op.get_bind().dialect.name == "sqlite":
        op.execute("""CREATE TRIGGER rotation_type_service_grants_insertion_order
                     AFTER INSERT ON rotation_type_service_grants
                     BEGIN
                         INSERT INTO record_insertions (table_name, record_id)
                         VALUES ('rotation_type_service_grants', NEW.id)
                         ON CONFLICT (table_name, record_id) DO NOTHING;
                     END""")
    else:
        op.execute("CREATE TRIGGER rotation_type_service_grants_insertion_order AFTER INSERT ON rotation_type_service_grants FOR EACH ROW EXECUTE FUNCTION record_insertion_order()")
    if op.get_bind().dialect.name == "postgresql":
        op.execute("""
            CREATE POLICY organisation_owner ON rotation_type_service_grants AS PERMISSIVE FOR ALL
            USING (organisation_id = current_setting('rota.organisation_id', true))
            WITH CHECK (organisation_id = current_setting('rota.organisation_id', true)
                        AND department_id IN (SELECT id FROM departments
                                              WHERE organisation_id = current_setting('rota.organisation_id', true)))
        """)
        op.execute("ALTER TABLE rotation_type_service_grants ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE rotation_type_service_grants FORCE ROW LEVEL SECURITY")


def downgrade():
    raise RuntimeError("Forward-only: retain rotation type service grants")
