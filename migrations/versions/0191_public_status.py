"""Add platform-owned public status notices and redacted intake."""
import sqlalchemy as sa
from alembic import op

revision = "0191_public_status"
down_revision = "0190_org_policy_blueprints"
branch_labels = depends_on = None
SAFETY_CLASS = "additive"


def upgrade():
    op.create_table(
        "status_notices",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("title", sa.String(120), nullable=False),
        sa.Column("summary", sa.String(1000), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ends_at", sa.DateTime(timezone=True)),
        sa.Column("updated_by", sa.String(36), sa.ForeignKey("identities.id")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("kind IN ('incident','maintenance')", name="ck_status_notices_kind"),
        sa.CheckConstraint("state IN ('investigating','identified','monitoring','resolved','scheduled','in_progress','completed')",
                          name="ck_status_notices_state"),
        sa.CheckConstraint("ends_at IS NULL OR ends_at > starts_at", name="ck_status_notices_window"),
    )
    op.create_index("ix_status_notices_window", "status_notices", ["starts_at", "ends_at", "state"])
    op.create_table(
        "status_intakes",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("message", sa.String(2000), nullable=False),
        sa.CheckConstraint("kind IN ('support','incident')", name="ck_status_intakes_kind"),
    )
    op.create_index("ix_status_intakes_created", "status_intakes", ["created_at"])


def downgrade():
    raise RuntimeError("Forward-only migration: retain public status data")
