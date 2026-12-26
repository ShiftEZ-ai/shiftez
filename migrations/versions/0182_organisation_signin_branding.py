"""Add organisation-owned sign-in and branding snapshots beside deployment fallbacks.

The rows start empty so an existing single-organisation deployment keeps using its current settings. Future
organisation-aware sign-in and branding flows can opt into a row without copying or changing installation data.
"""
from alembic import op
import sqlalchemy as sa


revision = "0182_organisation_signin_branding"
down_revision = "0181_organisation_settings"
branch_labels = depends_on = None
SAFETY_CLASS = "destructive"


def _organisation_policy(table):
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
        sa.Column("secret_ciphertext", sa.Text(), nullable=True),
        sa.Column("previous", sa.JSON(), nullable=True),
    )
    op.create_table(
        "organisation_branding",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("organisation_id", sa.String(36), sa.ForeignKey("organisations.id"), nullable=False, unique=True),
        sa.Column("data", sa.JSON(), server_default="{}", nullable=False),
        sa.Column("previous", sa.JSON(), nullable=True),
    )
    if op.get_bind().dialect.name == "postgresql":
        _organisation_policy("organisation_auth_configurations")
        _organisation_policy("organisation_branding")


def downgrade():
    raise RuntimeError("Forward-only migration: retain organisation sign-in and branding snapshots")
