"""Track catalogue-only updates to adopted blueprint metadata separately from planning inputs."""
from alembic import op
import sqlalchemy as sa

revision = "0201_blueprint_drift_revision"
down_revision = "0200_training_years"
branch_labels = depends_on = None
SAFETY_CLASS = "additive"


def upgrade():
    op.add_column("departments", sa.Column("blueprint_drift_revision", sa.Integer(), nullable=False, server_default="0"))


def downgrade():
    raise RuntimeError("Forward-only migration: retain department blueprint drift revisions")
