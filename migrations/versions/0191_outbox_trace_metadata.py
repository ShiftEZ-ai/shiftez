"""Keep originating trace metadata separate from durable outbox business payloads."""
from alembic import op
import sqlalchemy as sa


revision = '0191_outbox_trace_metadata'
<<<<<<< HEAD
down_revision = '0191_rotation_service_scope'
=======
down_revision = '0191_rotation_service_scope'
>>>>>>> 0dd54e0cb2 (fix(worker): reset trace context across tenant boundaries (#5807))
branch_labels = depends_on = None
SAFETY_CLASS = 'additive'


def upgrade():
    op.add_column('outbox', sa.Column('trace_metadata', sa.JSON(), nullable=True))


def downgrade():
    raise RuntimeError('Forward-only migration: retain outbox trace metadata')
