"""Start with empty, tenant-owned SCIM credentials and access history."""
from alembic import op
import sqlalchemy as sa

revision = "0219_scim_directory"
down_revision = "0199_hierarchical_settings"
branch_labels = depends_on = None
SAFETY_CLASS = "additive"


def upgrade():
    op.create_table(
        "scim_credentials",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("organisation_id", sa.String(36), sa.ForeignKey("organisations.id"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("token_hash", sa.String(64)),
        sa.UniqueConstraint("organisation_id", "id"),
    )
    op.execute("CREATE UNIQUE INDEX uq_scim_active ON scim_credentials (organisation_id) WHERE token_hash IS NOT NULL")
    op.create_table(
        "scim_events",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("organisation_id", sa.String(36), sa.ForeignKey("organisations.id"), nullable=False),
        sa.Column("credential_id", sa.String(36), nullable=False),
        sa.Column("action", sa.String(16), nullable=False),
        sa.Column("target_id", sa.String(36)),
        sa.Column("result_count", sa.Integer()),
        sa.Column("correlation_id", sa.String(64), nullable=False),
        sa.ForeignKeyConstraint(["organisation_id", "credential_id"],
                                ["scim_credentials.organisation_id", "scim_credentials.id"]),
    )
    op.create_index("ix_scim_history", "scim_events", ["organisation_id", "created_at"])
    if op.get_bind().dialect.name == "postgresql":
        op.execute("""
            CREATE POLICY organisation_owner ON scim_credentials AS PERMISSIVE FOR ALL
            USING (organisation_id = current_setting('rota.organisation_id', true))
            WITH CHECK (organisation_id = current_setting('rota.organisation_id', true))
        """)
        op.execute("ALTER TABLE scim_credentials ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE scim_credentials FORCE ROW LEVEL SECURITY")
        op.execute("""
            CREATE POLICY organisation_owner ON scim_events AS PERMISSIVE FOR ALL
            USING (organisation_id = current_setting('rota.organisation_id', true))
            WITH CHECK (organisation_id = current_setting('rota.organisation_id', true))
        """)
        op.execute("ALTER TABLE scim_events ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE scim_events FORCE ROW LEVEL SECURITY")


def downgrade():
    raise RuntimeError("Forward-only migration: retain SCIM history")
