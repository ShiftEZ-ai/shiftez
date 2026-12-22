"""Keep the steps before a feedback report: a list of closed-vocabulary breadcrumbs, empty for every earlier report."""
from alembic import op
import sqlalchemy as sa


revision = '0178_feedback_breadcrumbs'
down_revision = '0177_workspace_baseline_manifest'
branch_labels = depends_on = None
SAFETY_CLASS = 'additive'


def upgrade():
    op.add_column('feedback_reports', sa.Column('breadcrumbs', sa.JSON(), server_default='[]', nullable=False))


def downgrade():
    raise RuntimeError('Forward-only migration: retain feedback breadcrumbs')
