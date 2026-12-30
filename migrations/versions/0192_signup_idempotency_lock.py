"""Enforce one pending public signup per normalized email."""
import sqlalchemy as sa
from alembic import op

revision = "0192_signup_idempotency_lock"
down_revision = "0191_organisation_signups"
branch_labels = depends_on = None
SAFETY_CLASS = "destructive"


def upgrade():
    op.create_index(
        "uq_organisation_signups_pending_email",
        "organisation_signups",
        ["email_normalized"],
        unique=True,
        sqlite_where=sa.text("status = 'pending'"),
        postgresql_where=sa.text("status = 'pending'"),
    )


def downgrade():
    raise RuntimeError("Forward-only migration: retain signup idempotency constraint")
