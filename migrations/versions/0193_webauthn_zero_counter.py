"""Remember WebAuthn credentials that do not implement signature counters."""
import sqlalchemy as sa
from alembic import op

revision = '0193_webauthn_zero_counter'
down_revision = '0192_webauthn_assertion_state'
branch_labels = depends_on = None
SAFETY_CLASS = 'additive'


def upgrade():
    op.add_column('mfa_factors', sa.Column('counter_supported', sa.Boolean(), nullable=False, server_default=sa.true()))


def downgrade():
    raise RuntimeError('Forward-only migration: retain WebAuthn counter capability state')
