"""Bind each pending agent consent to the identity, department and organisation that started it.

Existing unclaimed rows have null ownership columns and are not matched by the new check, so they expire unused.
An earlier release ignores these nullable columns.
"""
from alembic import op
import sqlalchemy as sa


revision = '0182_agent_consent_ownership'
down_revision = '0181_organisation_settings'
branch_labels = depends_on = None
SAFETY_CLASS = 'additive'


def upgrade():
    op.add_column('agent_consents', sa.Column('organisation_id', sa.String(36), nullable=True))
    op.add_column('agent_consents', sa.Column('department_id', sa.String(36), nullable=True))
    op.add_column('agent_consents', sa.Column('identity_id', sa.String(36), nullable=True))


def downgrade():
    raise RuntimeError('Forward-only migration: retain agent consent ownership columns')
