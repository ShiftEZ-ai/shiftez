"""Add tenant overrides and verified pre-sign-in discovery names."""
from alembic import op
import sqlalchemy as sa

revision = "0221_organisation_auth_branding"
down_revision = "0199_hierarchical_settings"
branch_labels = depends_on = None
SAFETY_CLASS = "destructive"
DESTRUCTIVE_REVIEWED = "Creates empty tenant override and discovery relations and adds a nullable flow scope digest. Existing singleton settings and rows are preserved, with row-level security on tenant-owned override relations."


def _rls(table):
    op.execute(f"""
        CREATE POLICY organisation_owner ON {table} AS PERMISSIVE FOR ALL
        USING (organisation_id = current_setting('rota.organisation_id', true))
        WITH CHECK (organisation_id = current_setting('rota.organisation_id', true))
    """)
    op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")


def upgrade():
    op.create_table(
        "organisation_auth_configurations",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("organisation_id", sa.String(36), sa.ForeignKey("organisations.id"), nullable=False, unique=True),
        sa.Column("data", sa.JSON(), server_default="{}", nullable=False),
        sa.Column("secret_ciphertext", sa.Text()),
        sa.Column("previous", sa.JSON()),
    )
    op.create_table(
        "organisation_branding",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("organisation_id", sa.String(36), sa.ForeignKey("organisations.id"), nullable=False, unique=True),
        sa.Column("data", sa.JSON(), server_default="{}", nullable=False),
        sa.Column("previous", sa.JSON()),
    )
    op.create_table(
        "organisation_auth_domains",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("organisation_id", sa.String(36), sa.ForeignKey("organisations.id"), nullable=False),
        sa.Column("hostname", sa.String(253), nullable=False, unique=True),
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_organisation_auth_domains_organisation", "organisation_auth_domains", ["organisation_id"], unique=True)
    op.add_column("oidc_flows", sa.Column("scope_hash", sa.String(64)))
    if op.get_bind().dialect.name == "postgresql":
        for table in ("organisation_auth_configurations", "organisation_branding", "organisation_auth_domains"):
            _rls(table)
        op.execute("""
            CREATE POLICY verified_login ON organisation_auth_domains FOR SELECT
            USING (hostname = current_setting('rota.login_host', true))
        """)


def downgrade():
    raise RuntimeError("Forward-only migration: retain organisation authentication and branding")
