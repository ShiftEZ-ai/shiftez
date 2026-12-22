"""Add nullable closure provenance columns to shifts."""
from alembic import op
import sqlalchemy as sa

revision = '0174_shift_closure_metadata'
down_revision = '0173_person_test_classification'
branch_labels = depends_on = None
SAFETY_CLASS = 'additive'


def upgrade():
    op.add_column('shifts', sa.Column('closure_source_absences', sa.JSON(), nullable=True))
    op.add_column('shifts', sa.Column('closure_policy_id', sa.String(36), nullable=True))
    op.add_column('shifts', sa.Column('auto_closed', sa.Boolean(), nullable=False, server_default='false'))


def downgrade():
    raise RuntimeError('Forward-only migration: retain session closure provenance')
