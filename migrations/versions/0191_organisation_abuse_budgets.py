"""Add tenant-visible weighted abuse budget windows."""
import sqlalchemy as sa
from alembic import op

revision = "0191_organisation_abuse_budgets"
down_revision = "0190_org_policy_blueprints"
branch_labels = depends_on = None
SAFETY_CLASS = "additive"


def upgrade():
    op.create_table(
        "organisation_abuse_budgets",
        sa.Column("organisation_id", sa.String(36), sa.ForeignKey("organisations.id"), nullable=False),
        sa.Column("window_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("window_end", sa.DateTime(timezone=True), nullable=False),
        sa.Column("consumed", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("api_units", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("export_units", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("command_units", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("background_units", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("outbound_units", sa.Integer(), nullable=False, server_default="0"),
        sa.PrimaryKeyConstraint("organisation_id", "window_start"),
        sa.CheckConstraint("consumed >= 0"),
        sa.CheckConstraint("api_units >= 0 AND export_units >= 0 AND command_units >= 0"),
        sa.CheckConstraint("background_units >= 0 AND outbound_units >= 0"),
    )
    op.create_index("ix_organisation_abuse_budgets_window_end", "organisation_abuse_budgets", ["window_end"])
    if op.get_bind().dialect.name == "postgresql":
        op.execute("""
            CREATE POLICY organisation_owner ON organisation_abuse_budgets AS PERMISSIVE FOR ALL
            USING (organisation_id = current_setting('rota.organisation_id', true))
            WITH CHECK (organisation_id = current_setting('rota.organisation_id', true))
        """)
        op.execute("ALTER TABLE organisation_abuse_budgets ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE organisation_abuse_budgets FORCE ROW LEVEL SECURITY")


def downgrade():
    raise RuntimeError("Forward-only migration: retain tenant abuse budget evidence")
