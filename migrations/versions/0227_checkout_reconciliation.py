"""Retain unresolved payment evidence on the organisation's checkout."""
from alembic import op
import sqlalchemy as sa

revision = "0227_checkout_reconciliation"
down_revision = "0199_hierarchical_settings"
branch_labels = depends_on = None
SAFETY_CLASS = "additive"


def upgrade():
    op.add_column("billing_checkouts", sa.Column("reconciliation", sa.JSON(none_as_null=True), nullable=True))


def downgrade():
    raise RuntimeError("Forward-only migration: retain payment reconciliation evidence")
