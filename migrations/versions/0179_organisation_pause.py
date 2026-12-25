"""Let a platform operator pause one organisation. Every existing organisation stays active.

An earlier release neither reads nor writes these columns, so going back one version leaves a paused organisation open.
"""
from alembic import op
import sqlalchemy as sa


revision = '0179_organisation_pause'
down_revision = '0178_publication_rules'
branch_labels = depends_on = None
SAFETY_CLASS = 'additive'


def upgrade():
    op.add_column('organisations', sa.Column('paused_at', sa.DateTime(timezone=True), nullable=True))
    op.add_column('organisations', sa.Column('paused_reason', sa.String(500), nullable=True))


def downgrade():
    raise RuntimeError('Forward-only migration: retain which organisations are paused')
