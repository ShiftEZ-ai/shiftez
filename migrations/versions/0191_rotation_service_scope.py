"""Additive multi-service rotation scope with legacy service compatibility."""
from alembic import op
import sqlalchemy as sa

revision = "0191_rotation_service_scope"
down_revision = "0190_org_policy_blueprints"
branch_labels = depends_on = None
SAFETY_CLASS = "additive"


def upgrade():
    op.add_column("rotations", sa.Column("include_service_ids", sa.JSON(), nullable=False, server_default="[]"))
    op.add_column("rotations", sa.Column("exclude_service_ids", sa.JSON(), nullable=False, server_default="[]"))
def downgrade():
    raise RuntimeError("Forward-only: retain rotation service scope columns")
