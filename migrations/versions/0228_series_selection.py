"""Keep reviewed recurring series on a draft even when no sessions were created."""
from alembic import op
import sqlalchemy as sa

revision = "0228_series_selection"
down_revision = "0199_hierarchical_settings"
branch_labels = depends_on = None
SAFETY_CLASS = "additive"


def upgrade():
    op.add_column("workspaces", sa.Column("series_selection", sa.JSON(none_as_null=True), nullable=True))


def downgrade():
    raise RuntimeError("Forward-only migration: retain draft series selections")
