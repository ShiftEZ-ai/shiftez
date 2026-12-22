"""Store each draft's per-item configuration entries on its workspace."""
from alembic import op
import sqlalchemy as sa

revision = '0175_workspace_input_entries'
down_revision = '0174_shift_closure_metadata'
branch_labels = depends_on = None
SAFETY_CLASS = 'additive'


def upgrade():
    op.add_column('workspaces', sa.Column('input_entries', sa.JSON(), nullable=True))


def downgrade():
    raise RuntimeError('Forward-only migration: retain draft configuration entries')
