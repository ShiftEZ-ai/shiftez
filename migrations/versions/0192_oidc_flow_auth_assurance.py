"""Persist verified OIDC assurance while a department choice is pending."""
from alembic import op
import sqlalchemy as sa


revision = '0192_oidc_flow_auth_assurance'
down_revision = '0191_session_auth_assurance'
branch_labels = depends_on = None
SAFETY_CLASS = 'additive'


def upgrade():
    op.add_column('oidc_flows', sa.Column('auth_assurance', sa.String(32), nullable=True))
    op.add_column('oidc_flows', sa.Column('auth_assurance_at', sa.DateTime(timezone=True), nullable=True))


def downgrade():
    raise RuntimeError('Forward-only migration: retain OIDC flow authentication assurance')
