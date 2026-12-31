"""Organisation-owned encrypted email settings with deployment fallback.

The old department JSON remains readable for expand/contract compatibility.  New
organisation settings are written to this table and can be retired after all
deployments have completed the compatibility window.
"""
from alembic import op
import sqlalchemy as sa

revision = '0191_organisation_email_settings'
down_revision = '0190_org_policy_blueprints'
branch_labels = depends_on = None
SAFETY_CLASS = 'additive'


def upgrade():
    op.create_table(
        'organisation_email_settings',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('revision', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('organisation_id', sa.String(36), sa.ForeignKey('organisations.id'), nullable=False),
        sa.Column('encrypted_value', sa.Text(), nullable=False),
        sa.Column('envelope_kid', sa.String(32), nullable=False, server_default='default'),
        sa.Column('domain_verification', sa.JSON(), nullable=False, server_default='{}'),
        sa.Column('verified_at', sa.DateTime(timezone=True)),
        sa.UniqueConstraint('organisation_id'),
    )
    op.create_index('ix_organisation_email_settings_organisation_id', 'organisation_email_settings', ['organisation_id'])
    if op.get_bind().dialect.name == 'postgresql':
        op.execute("""
            CREATE POLICY organisation_owner ON organisation_email_settings AS PERMISSIVE FOR ALL
            USING (organisation_id = current_setting('rota.organisation_id', true))
            WITH CHECK (organisation_id = current_setting('rota.organisation_id', true))
        """)
        op.execute('ALTER TABLE organisation_email_settings ENABLE ROW LEVEL SECURITY')
        op.execute('ALTER TABLE organisation_email_settings FORCE ROW LEVEL SECURITY')


def downgrade():
    raise RuntimeError('Forward-only: retain organisation email ciphertext and verification evidence')
