"""Keep bounded tool diagnostics alongside the original agent call evidence."""
from alembic import op
import sqlalchemy as sa

revision = "0220_agent_call_diagnostics"
down_revision = "0199_hierarchical_settings"
branch_labels = depends_on = None
SAFETY_CLASS = "additive"


def upgrade():
    op.add_column("agent_calls", sa.Column("transport_status", sa.Integer(), nullable=True))
    op.add_column("agent_calls", sa.Column("downstream_status", sa.Integer(), nullable=True))
    op.add_column("agent_calls", sa.Column("elapsed_ms", sa.BigInteger(), nullable=True))
    op.add_column("agent_calls", sa.Column("error_code", sa.String(80), nullable=True))


def downgrade():
    raise RuntimeError("Forward-only migration: retain agent call diagnostics")
