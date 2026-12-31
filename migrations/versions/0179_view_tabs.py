"""Keep how each person arranged the view tabs of a list, beside the view they open first."""
from alembic import op
import sqlalchemy as sa

revision = '0179_view_tabs'
down_revision = '0178_publication_rules'
branch_labels = depends_on = None
SAFETY_CLASS = 'additive'


def upgrade():
    op.add_column('table_view_defaults', sa.Column('tabs', sa.JSON(), nullable=True))


def downgrade():
    raise RuntimeError('Forward-only: retain each person\'s arrangement of their view tabs')
