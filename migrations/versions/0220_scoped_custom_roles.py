"""Department-scoped definitions and time-limited grants on existing staff bindings."""
from alembic import op
import sqlalchemy as sa

revision = "0220_scoped_custom_roles"
down_revision = "0199_hierarchical_settings"
branch_labels = depends_on = None
SAFETY_CLASS = "additive"


def upgrade():
    op.create_index("uq_role_bindings_department_id_id", "role_bindings", ["department_id", "id"], unique=True)
    op.create_table(
        "custom_roles",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("organisation_id", sa.String(36), sa.ForeignKey("organisations.id"), nullable=False),
        sa.Column("department_id", sa.String(36), nullable=False),
        sa.Column("name", sa.String(160), nullable=False),
        sa.Column("capabilities", sa.JSON(), nullable=False),
        sa.ForeignKeyConstraint(["organisation_id", "department_id"], ["departments.organisation_id", "departments.id"]),
        sa.UniqueConstraint("organisation_id", "department_id", "id"),
        sa.UniqueConstraint("department_id", "name"),
    )
    op.create_table(
        "custom_role_grants",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("organisation_id", sa.String(36), sa.ForeignKey("organisations.id"), nullable=False),
        sa.Column("department_id", sa.String(36), nullable=False),
        sa.Column("role_id", sa.String(36), nullable=False),
        sa.Column("binding_id", sa.String(36), nullable=False),
        sa.Column("binding_revision", sa.Integer(), nullable=False),
        sa.Column("starts_on", sa.Date(), nullable=False),
        sa.Column("ends_on", sa.Date(), nullable=False),
        sa.Column("revoked", sa.Boolean(), nullable=False),
        sa.ForeignKeyConstraint(["organisation_id", "department_id"], ["departments.organisation_id", "departments.id"]),
        sa.ForeignKeyConstraint(["organisation_id", "department_id", "role_id"],
                                ["custom_roles.organisation_id", "custom_roles.department_id", "custom_roles.id"]),
        sa.ForeignKeyConstraint(["department_id", "binding_id"], ["role_bindings.department_id", "role_bindings.id"]),
        sa.CheckConstraint("ends_on > starts_on"),
    )
    op.create_index("ix_custom_grants_binding", "custom_role_grants",
                    ["department_id", "binding_id", "revoked", "ends_on"])
    if op.get_bind().dialect.name == "postgresql":
        op.execute("""
            CREATE POLICY organisation_owner ON custom_roles AS PERMISSIVE FOR ALL
            USING (organisation_id = current_setting('rota.organisation_id', true))
            WITH CHECK (organisation_id = current_setting('rota.organisation_id', true))
        """)
        op.execute("ALTER TABLE custom_roles ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE custom_roles FORCE ROW LEVEL SECURITY")
        op.execute("""
            CREATE POLICY organisation_owner ON custom_role_grants AS PERMISSIVE FOR ALL
            USING (organisation_id = current_setting('rota.organisation_id', true))
            WITH CHECK (organisation_id = current_setting('rota.organisation_id', true))
        """)
        op.execute("ALTER TABLE custom_role_grants ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE custom_role_grants FORCE ROW LEVEL SECURITY")


def downgrade():
    raise RuntimeError("Forward-only migration: retain scoped role evidence")
