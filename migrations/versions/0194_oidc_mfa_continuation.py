"""Persist the organisation-bound MFA state of an OIDC continuation."""
import sqlalchemy as sa
from alembic import op

revision = '0194_oidc_mfa_continuation'
down_revision = '0193_webauthn_zero_counter'
branch_labels = depends_on = None
SAFETY_CLASS = 'additive'


def upgrade():
    op.add_column('oidc_flows', sa.Column('mfa_required', sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column('oidc_flows', sa.Column('mfa_department_id', sa.String(36)))


def downgrade():
    raise RuntimeError('Forward-only migration: retain OIDC MFA continuation state')
