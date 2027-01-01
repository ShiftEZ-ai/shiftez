"""Record the organisation's authoritative hold independently of catalogue edits."""
import sqlalchemy as sa
from alembic import op

revision = "0215_person_legal_hold"
down_revision = "0199_hierarchical_settings"
branch_labels = depends_on = None
SAFETY_CLASS = "additive"


def upgrade():
    op.add_column("people", sa.Column("legal_hold", sa.Boolean(), nullable=True, server_default=sa.false()))


def downgrade():
    raise RuntimeError("Forward-only migration: retain legal holds")
