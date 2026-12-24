"""Add nullable trace_metadata columns to jobs and outbox."""
from alembic import op
import sqlalchemy as sa

revision = '0179_job_outbox_trace_metadata'
down_revision = '0178_publication_rules'
branch_labels = depends_on = None
SAFETY_CLASS = 'additive'


def upgrade():
    op.add_column('jobs', sa.Column('trace_metadata', sa.JSON(), nullable=True))
    op.add_column('outbox', sa.Column('trace_metadata', sa.JSON(), nullable=True))


def downgrade():
    raise RuntimeError('Forward-only migration: retain job and outbox trace metadata')
