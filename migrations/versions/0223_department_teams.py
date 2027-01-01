"""Department-owned teams, memberships and independent team settings."""
from alembic import op
import sqlalchemy as sa

revision = "0223_department_teams"
down_revision = "0199_hierarchical_settings"
branch_labels = depends_on = None
SAFETY_CLASS = "additive"


def upgrade():
    op.create_table(
        "teams",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("organisation_id", sa.String(36), sa.ForeignKey("organisations.id"), nullable=False),
        sa.Column("department_id", sa.String(36), nullable=False),
        sa.Column("name", sa.String(160), nullable=False),
        sa.Column("archived_at", sa.DateTime(timezone=True)),
        sa.ForeignKeyConstraint(["organisation_id", "department_id"], ["departments.organisation_id", "departments.id"]),
        sa.UniqueConstraint("organisation_id", "department_id", "id"),
        sa.UniqueConstraint("organisation_id", "department_id", "name"),
        sa.CheckConstraint("name <> ''"),
    )
    op.create_table(
        "team_memberships",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("organisation_id", sa.String(36), nullable=False),
        sa.Column("department_id", sa.String(36), nullable=False),
        sa.Column("team_id", sa.String(36), nullable=False),
        sa.Column("person_id", sa.String(36), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.ForeignKeyConstraint(["organisation_id", "department_id", "team_id"],
                                ["teams.organisation_id", "teams.department_id", "teams.id"]),
        sa.ForeignKeyConstraint(["organisation_id", "person_id"], ["people.organisation_id", "people.id"]),
        sa.UniqueConstraint("organisation_id", "department_id", "team_id", "person_id"),
    )
    op.create_index("ix_team_memberships_person", "team_memberships", ["organisation_id", "person_id"])
    op.create_table(
        "team_settings",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("organisation_id", sa.String(36), nullable=False),
        sa.Column("department_id", sa.String(36), nullable=False),
        sa.Column("scope_id", sa.String(36), nullable=False),
        sa.Column("setting_key", sa.String(120), nullable=False),
        sa.Column("value", sa.JSON(none_as_null=True)),
        sa.Column("state", sa.String(12), nullable=False, server_default="override"),
        sa.Column("locked_by", sa.String(120)),
        sa.Column("overridden_at", sa.DateTime(timezone=True)),
        sa.Column("updated_by", sa.String(36), sa.ForeignKey("identities.id")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("compliance_floor_id", sa.String(36)),
        sa.ForeignKeyConstraint(["organisation_id", "department_id", "scope_id"],
                                ["teams.organisation_id", "teams.department_id", "teams.id"]),
        sa.ForeignKeyConstraint(["organisation_id", "compliance_floor_id"],
                                ["organisation_compliance_floors.organisation_id", "organisation_compliance_floors.id"]),
        sa.UniqueConstraint("organisation_id", "department_id", "scope_id", "setting_key"),
        sa.CheckConstraint("state IN ('inherit','override','locked')"),
        sa.CheckConstraint("state = 'inherit' OR value IS NOT NULL"),
    )
    if op.get_bind().dialect.name == "postgresql":
        op.execute("""
            CREATE POLICY organisation_owner ON teams AS PERMISSIVE FOR ALL
            USING (organisation_id = current_setting('rota.organisation_id', true))
            WITH CHECK (organisation_id = current_setting('rota.organisation_id', true))
        """)
        op.execute("ALTER TABLE teams ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE teams FORCE ROW LEVEL SECURITY")
        op.execute("""
            CREATE POLICY organisation_owner ON team_memberships AS PERMISSIVE FOR ALL
            USING (organisation_id = current_setting('rota.organisation_id', true))
            WITH CHECK (organisation_id = current_setting('rota.organisation_id', true))
        """)
        op.execute("ALTER TABLE team_memberships ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE team_memberships FORCE ROW LEVEL SECURITY")
        op.execute("""
            CREATE POLICY organisation_owner ON team_settings AS PERMISSIVE FOR ALL
            USING (organisation_id = current_setting('rota.organisation_id', true))
            WITH CHECK (organisation_id = current_setting('rota.organisation_id', true))
        """)
        op.execute("ALTER TABLE team_settings ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE team_settings FORCE ROW LEVEL SECURITY")


def downgrade():
    raise RuntimeError("Forward-only migration: retain teams and their settings")
