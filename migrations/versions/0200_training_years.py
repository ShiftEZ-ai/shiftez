"""Optional dated training years on a programme membership."""
from alembic import op
import sqlalchemy as sa

revision = "0200_training_years"
down_revision = "0199_hierarchical_settings"
branch_labels = depends_on = None
SAFETY_CLASS = "additive"


def upgrade():
    op.add_column("programme_memberships", sa.Column("training_years", sa.JSON(), nullable=False, server_default="[]"))


def downgrade():
    raise RuntimeError("Forward-only migration: retain recorded training years")
