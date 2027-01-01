"""Add platform-owned public status notices and redacted intake."""
import sqlalchemy as sa
from alembic import op

revision = "0204_public_status"
down_revision = "0199_hierarchical_settings"
branch_labels = depends_on = None
SAFETY_CLASS = "additive"


def upgrade():
    op.create_table(
        "status_notices",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("component", sa.String(16), nullable=False),
        sa.Column("approved", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ends_at", sa.DateTime(timezone=True)),
        sa.Column("updated_by", sa.String(36), sa.ForeignKey("identities.id")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("kind IN ('incident','maintenance')", name="ck_status_notices_kind"),
        sa.CheckConstraint("state IN ('investigating','identified','monitoring','resolved','scheduled','in_progress','completed')",
                          name="ck_status_notices_state"),
        sa.CheckConstraint("component IN ('api','database','worker')", name="ck_status_component"),
        sa.CheckConstraint("ends_at IS NULL OR ends_at > starts_at", name="ck_status_notices_window"),
    )
    op.create_index("ix_status_notices_window", "status_notices", ["approved", "starts_at", "id"])
    op.create_table(
        "status_intakes",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("area", sa.String(16), nullable=False),
        sa.Column("symptom", sa.String(16), nullable=False),
        sa.CheckConstraint("area IN ('sign_in','schedule','requests','notifications','calendar','other')", name="ck_status_area"),
        sa.CheckConstraint("symptom IN ('unavailable','slow','error','missing_update','help')", name="ck_status_symptom"),
        sa.CheckConstraint("kind IN ('support','incident')", name="ck_status_intakes_kind"),
    )
    op.create_index("ix_status_intakes_created", "status_intakes", ["created_at", "id"])


def downgrade():
    raise RuntimeError("Forward-only migration: retain public status data")
