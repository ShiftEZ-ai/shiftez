"""Persist poison-job state on existing jobs and outbox rows."""
from alembic import op
import sqlalchemy as sa

revision = '0192_durable_dead_letters'
down_revision = '0190_org_policy_blueprints'
branch_labels = depends_on = None
SAFETY_CLASS = 'additive'


def upgrade():
    op.add_column('jobs', sa.Column('first_failed_at', sa.DateTime(timezone=True), nullable=True))
    op.add_column('jobs', sa.Column('dead_lettered_at', sa.DateTime(timezone=True), nullable=True))
    op.add_column('outbox', sa.Column('first_failed_at', sa.DateTime(timezone=True), nullable=True))
    op.add_column('outbox', sa.Column('dead_lettered_at', sa.DateTime(timezone=True), nullable=True))
    op.add_column('jobs', sa.Column('terminal_failure_code', sa.String(80), nullable=True))
    op.add_column('outbox', sa.Column('dead_letter_reason', sa.String(80), nullable=True))
    op.create_index('ix_jobs_dead_letter_department', 'jobs', ['department_id', 'dead_lettered_at'])
    op.create_index('ix_outbox_dead_letter_department', 'outbox', ['department_id', 'dead_lettered_at'])


def downgrade():
    raise RuntimeError('Forward-only migration: retain durable dead-letter state')
