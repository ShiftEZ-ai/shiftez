"""Let each installation, and each pause, say whether an organisation pays for the days it is paused.

By default it does not. An earlier release reads neither column and bills those days, so going back one version changes only
the pauses that end while it runs.
"""
from alembic import op
import sqlalchemy as sa


revision = '0187_paused_billing'
down_revision = '0186_payment_provider'
branch_labels = depends_on = None
SAFETY_CLASS = 'additive'


def upgrade():
    op.add_column('invoice_settings', sa.Column('bill_paused', sa.Boolean(), server_default=sa.false(), nullable=False))
    op.add_column('organisations', sa.Column('pause_billed', sa.Boolean(), nullable=True))


def downgrade():
    raise RuntimeError('Forward-only migration: retain whether paused days are billed')
