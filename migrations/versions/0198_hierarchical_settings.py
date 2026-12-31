"""Add the tenant-safe system configuration hierarchy and provenance columns."""
from alembic import op
import sqlalchemy as sa


revision = "0198_hierarchical_settings"
down_revision = "0196_capacity_slot_closures"
branch_labels = depends_on = None
SAFETY_CLASS = "destructive"


def upgrade():
    op.create_table(
        "hierarchical_settings",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("organisation_id", sa.String(36), sa.ForeignKey("organisations.id"), nullable=True),
        sa.Column("scope_type", sa.String(16), nullable=False),
        sa.Column("scope_id", sa.String(36), nullable=False),
        sa.Column("setting_key", sa.String(120), nullable=False),
        sa.Column("value", sa.JSON(), nullable=True),
        sa.Column("state", sa.String(12), nullable=False, server_default="override"),
        # Stores scope-prefixed provenance such as organisation:<uuid>.
        sa.Column("locked_by", sa.String(120), nullable=True),
        sa.Column("compliance_floor_id", sa.String(36),
                  sa.ForeignKey("organisation_compliance_floors.id"), nullable=True),
        sa.Column("overridden_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_by", sa.String(36), sa.ForeignKey("identities.id"), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("organisation_id", "scope_type", "scope_id", "setting_key",
                            name="uq_hierarchical_settings_scope_key"),
        sa.CheckConstraint("scope_type IN ('system','organisation','site','location','department','team','user')",
                           name="ck_hierarchical_settings_scope_type"),
        sa.CheckConstraint("state IN ('inherit','override','locked')", name="ck_hierarchical_settings_state"),
        sa.CheckConstraint("(scope_type = 'system' AND organisation_id IS NULL AND scope_id = 'system') OR "
                           "(scope_type <> 'system' AND organisation_id IS NOT NULL)",
                           name="ck_hierarchical_settings_owner"),
        sa.CheckConstraint("state = 'inherit' OR value IS NOT NULL", name="ck_hierarchical_settings_value"),
    )
    op.create_index("ix_hierarchical_settings_lookup", "hierarchical_settings",
                    ["organisation_id", "setting_key", "scope_type", "scope_id"])
    op.create_index("uq_hierarchical_settings_system_key", "hierarchical_settings",
                    ["scope_type", "scope_id", "setting_key"], unique=True,
                    postgresql_where=sa.text("organisation_id IS NULL"),
                    sqlite_where=sa.text("organisation_id IS NULL"))
    if op.get_bind().dialect.name == "postgresql":
        # Only the small installation-default allowlist is public to tenants. Platform
        # sessions opt into broader system reads and writes with transaction-local GUCs.
        op.execute("""
            CREATE POLICY hierarchical_settings_read ON hierarchical_settings FOR SELECT
            USING (organisation_id = current_setting('rota.organisation_id', true)
                   OR (organisation_id IS NULL AND
                       (setting_key::text IN ('timezone'::text, 'default_timezone'::text)
                        OR current_setting('rota.platform_read', true) = '1')))
        """)
        op.execute("""
            CREATE POLICY hierarchical_settings_tenant_write ON hierarchical_settings FOR ALL
            USING (organisation_id = current_setting('rota.organisation_id', true))
            WITH CHECK (organisation_id = current_setting('rota.organisation_id', true))
        """)
        op.execute("""
            CREATE POLICY hierarchical_settings_platform_write ON hierarchical_settings FOR ALL
            USING (organisation_id IS NULL AND current_setting('rota.platform_write', true) = '1')
            WITH CHECK (organisation_id IS NULL AND current_setting('rota.platform_write', true) = '1')
        """)
        op.execute("ALTER TABLE hierarchical_settings ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE hierarchical_settings FORCE ROW LEVEL SECURITY")


def downgrade():
    raise RuntimeError("Forward-only migration: retain hierarchical settings")
