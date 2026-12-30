"""Persist WebAuthn origin, RP binding, and replay evidence for passkeys."""
from alembic import op
import sqlalchemy as sa

revision = '0192_webauthn_assertion_state'
down_revision = '0191_enterprise_auth_context'
branch_labels = depends_on = None
SAFETY_CLASS = 'additive'


def upgrade():
    op.add_column('mfa_factors', sa.Column('origin', sa.String(512)))
    op.add_column('mfa_factors', sa.Column('rp_id', sa.String(255)))
    op.add_column('mfa_factors', sa.Column('last_assertion_hash', sa.String(64)))


def downgrade():
    raise RuntimeError('Forward-only migration: retain WebAuthn replay evidence')
