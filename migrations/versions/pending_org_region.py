"""Keep pre-upgrade organisations on their installation's storage without rewriting rows."""
from alembic import op
import sqlalchemy as sa

revision = "pending_org_region"
down_revision = "0197_accounting_calendars"
branch_labels = depends_on = None
SAFETY_CLASS = "additive"


def upgrade():
    op.add_column("organisations", sa.Column("data_region", sa.String(64), nullable=True))


def downgrade():
    raise RuntimeError("Forward-only migration: retain organisation data-region assignments")
