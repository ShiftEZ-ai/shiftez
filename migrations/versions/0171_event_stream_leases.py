"""Share event stream admission across API processes."""
from alembic import op
import sqlalchemy as sa


revision = '0171_event_stream_leases'
down_revision = '0170_published_rota_ownership'
branch_labels = depends_on = None
SAFETY_CLASS = 'additive'


def upgrade():
    op.create_table('event_stream_leases',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('identity_id', sa.String(36), sa.ForeignKey('identities.id', ondelete='CASCADE'), nullable=False),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False))
    op.create_index('ix_event_stream_leases_identity_expiry', 'event_stream_leases', ['identity_id', 'expires_at'])
    op.create_index('ix_event_stream_leases_expires_at', 'event_stream_leases', ['expires_at'])


def downgrade():
    raise RuntimeError('Forward-only migration: retain the shared event stream lease table')
