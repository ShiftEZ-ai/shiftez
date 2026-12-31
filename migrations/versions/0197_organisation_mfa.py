"""Store confirmed authenticators and preserve MFA across the OIDC department step."""
from alembic import op
import sqlalchemy as sa

revision = "0197_organisation_mfa"
down_revision = "0196_capacity_slot_closures"
branch_labels = depends_on = None
SAFETY_CLASS = "additive"


def upgrade():
    op.create_table("mfa_factors",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("organisation_id", sa.String(36), sa.ForeignKey("organisations.id"), nullable=False),
        sa.Column("identity_id", sa.String(36), sa.ForeignKey("identities.id"), nullable=False),
        sa.Column("secret_encrypted", sa.Text(), nullable=False),
        sa.Column("last_counter", sa.BigInteger(), nullable=False),
        sa.Column("recovery_hashes", sa.JSON(), nullable=False),
        sa.UniqueConstraint("organisation_id", "identity_id"))
    op.add_column("oidc_flows", sa.Column("mfa_required", sa.Boolean(), nullable=False, server_default=sa.false()))
    if op.get_bind().dialect.name == "postgresql":
        op.execute("""
            CREATE POLICY organisation_owner ON mfa_factors AS PERMISSIVE FOR ALL
            USING (organisation_id = current_setting('rota.organisation_id', true))
            WITH CHECK (organisation_id = current_setting('rota.organisation_id', true))
        """)
        op.execute("ALTER TABLE mfa_factors ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE mfa_factors FORCE ROW LEVEL SECURITY")


def downgrade():
    raise RuntimeError("Forward-only migration: retain authenticators")
