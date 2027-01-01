"""Add sign-in lifetime and continuation records."""
from alembic import op
import sqlalchemy as sa

revision = "0201_session_continuity"
down_revision = "0199_hierarchical_settings"
branch_labels = depends_on = None
SAFETY_CLASS = "additive"


def upgrade():
    op.add_column("sessions", sa.Column("authentication_expires_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("sessions", sa.Column("context_changed", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.create_table(
        "session_continuations",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("session_id", sa.String(36), sa.ForeignKey("sessions.id", ondelete="CASCADE"),
                  nullable=False, unique=True),
    )
    op.create_table(
        "session_logout_proofs",
        sa.Column("token_hash", sa.String(64), primary_key=True),
        sa.Column("csrf_hash", sa.String(64), nullable=False),
        sa.Column("presented_session_id", sa.String(36), nullable=False),
        sa.Column("continuation_id", sa.String(36), sa.ForeignKey("session_continuations.id", ondelete="CASCADE"),
                  nullable=False),
    )
    op.create_index("ix_session_logout_binding", "session_logout_proofs", ["continuation_id", "presented_session_id"])


def downgrade():
    raise RuntimeError("Forward-only migration: retain session continuity records")
