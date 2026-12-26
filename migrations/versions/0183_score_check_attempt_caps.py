"""Bound score-check lease recovery after repeated crashes before provider audit."""
from alembic import op
import sqlalchemy as sa


revision = '0183_score_check_attempt_caps'
down_revision = '0182_billing_plans'
branch_labels = depends_on = None
SAFETY_CLASS = 'additive'


def upgrade():
    op.add_column('score_check_extraction_jobs', sa.Column('attempts', sa.Integer(),
                  sa.CheckConstraint('attempts >= 0', name='ck_score_check_jobs_attempts_nonnegative'),
                  server_default='0', nullable=False))
    op.add_column('score_check_extraction_jobs', sa.Column('max_attempts', sa.Integer(),
                  sa.CheckConstraint('max_attempts >= 1', name='ck_score_check_jobs_max_attempts_positive'),
                  server_default='3', nullable=False))


def downgrade():
    raise RuntimeError('Forward-only migration: retain score-check attempt evidence')
