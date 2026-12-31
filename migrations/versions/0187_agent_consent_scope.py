"""Record the organisation, department and identity for pending agent consents.

The columns are nullable so pending rows written by the previous release remain
upgrade-compatible. The service rejects rows without a complete scope before
opening or deciding them.
"""
from alembic import op
import sqlalchemy as sa


revision = '0187_agent_consent_scope'
down_revision = '0186_payment_provider'
branch_labels = depends_on = None
SAFETY_CLASS = 'additive'


def upgrade():
    op.add_column('agent_consents', sa.Column('organisation_id', sa.String(36), nullable=True))
    op.add_column('agent_consents', sa.Column('department_id', sa.String(36), nullable=True))
    op.add_column('agent_consents', sa.Column('identity_id', sa.String(36), nullable=True))
    op.create_index('ix_agent_consents_scope', 'agent_consents',
                    ['organisation_id', 'department_id', 'identity_id'])


def downgrade():
    raise RuntimeError('Forward-only migration: retain pending agent consent scope')
