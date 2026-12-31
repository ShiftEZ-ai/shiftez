"""Separate installation defaults from organisation-owned hierarchy nodes."""
from alembic import op
import sqlalchemy as sa

revision = "0199_hierarchical_settings"
down_revision = "0197_accounting_calendars"
branch_labels = depends_on = None
SAFETY_CLASS = "destructive"


def _setting_columns():
    return (
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("setting_key", sa.String(120), nullable=False),
        sa.Column("value", sa.JSON(none_as_null=True)),
        sa.Column("state", sa.String(12), nullable=False, server_default="override"),
        sa.Column("locked_by", sa.String(120)),
        sa.Column("overridden_at", sa.DateTime(timezone=True)),
        sa.Column("updated_by", sa.String(36), sa.ForeignKey("identities.id")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("state IN ('inherit','override','locked')"),
        sa.CheckConstraint("state = 'inherit' OR value IS NOT NULL"),
    )


def upgrade():
    op.create_index("uq_setting_floor_owner", "organisation_compliance_floors", ["organisation_id", "id"], unique=True)
    op.create_table("installation_settings", *_setting_columns(), sa.UniqueConstraint("setting_key"))
    op.create_table(
        "hierarchical_settings", *_setting_columns(),
        sa.Column("organisation_id", sa.String(36), sa.ForeignKey("organisations.id"), nullable=False),
        sa.Column("scope_type", sa.String(16), nullable=False),
        sa.Column("scope_id", sa.String(36), nullable=False),
        sa.Column("compliance_floor_id", sa.String(36)),
        sa.ForeignKeyConstraint(["organisation_id", "compliance_floor_id"],
                                ["organisation_compliance_floors.organisation_id", "organisation_compliance_floors.id"]),
        sa.UniqueConstraint("organisation_id", "setting_key", "scope_type", "scope_id"),
        sa.CheckConstraint("scope_type IN ('organisation','location','department','user')"),
    )
    if op.get_bind().dialect.name == "postgresql":
        op.execute("""
            CREATE POLICY organisation_owner ON hierarchical_settings FOR ALL
            USING (organisation_id = current_setting('rota.organisation_id', true))
            WITH CHECK (organisation_id = current_setting('rota.organisation_id', true))
        """)
        op.execute("""
            CREATE POLICY installation_read ON installation_settings FOR SELECT
            USING (setting_key::text IN ('timezone'::text, 'default_timezone'::text)
                   OR current_setting('rota.platform_read', true) = '1')
        """)
        op.execute("""
            CREATE POLICY installation_write ON installation_settings FOR ALL
            USING (current_setting('rota.platform_write', true) = '1')
            WITH CHECK (current_setting('rota.platform_write', true) = '1')
        """)
        op.execute("ALTER TABLE hierarchical_settings ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE hierarchical_settings FORCE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE installation_settings ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE installation_settings FORCE ROW LEVEL SECURITY")


def downgrade():
    raise RuntimeError("Forward-only migration: retain hierarchical settings")
