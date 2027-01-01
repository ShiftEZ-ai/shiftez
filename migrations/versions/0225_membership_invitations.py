"""Store tenant-scoped membership proposals separately from credentials and live roles."""
from alembic import op
import sqlalchemy as sa

revision = "0225_membership_invitations"
down_revision = "0199_hierarchical_settings"
branch_labels = depends_on = None
SAFETY_CLASS = "additive"


def upgrade():
    op.create_table(
        "membership_invitations",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("organisation_id", sa.String(36), sa.ForeignKey("organisations.id"), nullable=False),
        sa.Column("department_id", sa.String(36), nullable=False),
        sa.Column("created_by", sa.String(36), sa.ForeignKey("identities.id"), nullable=False),
        sa.Column("recipient_digest", sa.String(64), nullable=False),
        sa.Column("role", sa.String(32), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("decision", sa.String(12)),
        sa.Column("decided_by", sa.String(36), sa.ForeignKey("identities.id")),
        sa.Column("decided_at", sa.DateTime(timezone=True)),
        sa.ForeignKeyConstraint(["organisation_id", "department_id"], ["departments.organisation_id", "departments.id"],
                                name="fk_membership_invitation_department"),
        sa.CheckConstraint("role IN ('staff','coordinator','approver','credentialer','programme_lead')",
                           name="ck_membership_invitation_role"),
        sa.CheckConstraint("expires_at > created_at", name="ck_membership_invitation_expiry"),
        sa.CheckConstraint("(decision IS NULL AND decided_at IS NULL AND decided_by IS NULL) OR "
                           "(decision IS NOT NULL AND decision IN ('accepted','declined','revoked') "
                           "AND decided_by IS NOT NULL AND decided_at IS NOT NULL "
                           "AND decided_at >= created_at AND decided_at < expires_at)",
                           name="ck_membership_invitation_decision"),
    )
    op.create_index("ix_membership_invitation_scope", "membership_invitations",
                    ["organisation_id", "department_id", "expires_at"])
    if op.get_bind().dialect.name == "postgresql":
        op.execute("""
            CREATE POLICY organisation_owner ON membership_invitations AS PERMISSIVE FOR ALL
            USING (organisation_id = current_setting('rota.organisation_id', true))
            WITH CHECK (organisation_id = current_setting('rota.organisation_id', true))
        """)
        op.execute("ALTER TABLE membership_invitations ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE membership_invitations FORCE ROW LEVEL SECURITY")


def downgrade():
    raise RuntimeError("Forward-only migration: retain membership invitation decisions")
