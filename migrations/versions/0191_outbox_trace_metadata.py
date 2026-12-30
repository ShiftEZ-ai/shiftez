"""Keep originating trace metadata separate from durable async business payloads."""
from alembic import op
import sqlalchemy as sa


revision = '0191_outbox_trace_metadata'
down_revision = '0191_rotation_service_scope'
branch_labels = depends_on = None
SAFETY_CLASS = 'additive'


def upgrade():
    op.add_column('outbox', sa.Column('trace_metadata', sa.JSON(), nullable=True))
    op.add_column('jobs', sa.Column('trace_metadata', sa.JSON(), nullable=True))


def downgrade():
    raise RuntimeError('Forward-only migration: retain outbox trace metadata')
