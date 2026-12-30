"""Add organisation auth policy, MFA factors, recovery codes, and session IP metadata."""
from alembic import op
import sqlalchemy as sa

revision = '0191_enterprise_auth_context'
down_revision = '0191_rotation_service_scope'
branch_labels = depends_on = None
SAFETY_CLASS = 'destructive'


def upgrade():
    op.create_table('organisation_auth_policies',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('revision', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('organisation_id', sa.String(36), sa.ForeignKey('organisations.id'), nullable=False, unique=True),
        sa.Column('mfa_required', sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column('mfa_methods', sa.JSON(), nullable=False, server_default='["totp", "webauthn", "recovery"]'),
        sa.Column('session_idle_minutes', sa.Integer()),
        sa.Column('session_max_hours', sa.Integer()),
        sa.Column('session_idle_unlimited', sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column('session_max_unlimited', sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.CheckConstraint('session_idle_minutes IS NULL OR session_idle_minutes >= 5', name='ck_org_auth_idle'),
        sa.CheckConstraint('session_max_hours IS NULL OR session_max_hours >= 1', name='ck_org_auth_max'))
    op.create_index('ix_org_auth_policies_organisation', 'organisation_auth_policies', ['organisation_id'])
    op.create_table('mfa_factors',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('revision', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('organisation_id', sa.String(36), sa.ForeignKey('organisations.id'), nullable=False),
        sa.Column('identity_id', sa.String(36), sa.ForeignKey('identities.id'), nullable=False),
        sa.Column('kind', sa.String(16), nullable=False),
        sa.Column('label', sa.String(100), nullable=False),
        sa.Column('secret_encrypted', sa.Text()),
        sa.Column('credential_id', sa.String(512)),
        sa.Column('public_key', sa.Text()),
        sa.Column('sign_count', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('verified_at', sa.DateTime(timezone=True)),
        sa.Column('revoked_at', sa.DateTime(timezone=True)),
        sa.Column('last_used_at', sa.DateTime(timezone=True)),
        sa.CheckConstraint("kind IN ('totp','webauthn')", name='ck_mfa_factors_kind'),
        sa.UniqueConstraint('organisation_id', 'identity_id', 'credential_id', name='uq_mfa_factor_credential'))
    op.create_index('ix_mfa_factors_identity_live', 'mfa_factors', ['organisation_id', 'identity_id', 'revoked_at'])
    op.create_table('mfa_recovery_codes',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('revision', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('organisation_id', sa.String(36), sa.ForeignKey('organisations.id'), nullable=False),
        sa.Column('identity_id', sa.String(36), sa.ForeignKey('identities.id'), nullable=False),
        sa.Column('code_hash', sa.String(64), nullable=False),
        sa.Column('used_at', sa.DateTime(timezone=True)),
        sa.UniqueConstraint('organisation_id', 'identity_id', 'code_hash'))
    op.add_column('sessions', sa.Column('ip_address', sa.String(45)))
    if op.get_bind().dialect.name == 'postgresql':
        for table in ('organisation_auth_policies', 'mfa_factors', 'mfa_recovery_codes'):
            op.execute(f"""CREATE POLICY organisation_owner ON {table} AS PERMISSIVE FOR ALL
                USING (organisation_id = current_setting('rota.organisation_id', true))
                WITH CHECK (organisation_id = current_setting('rota.organisation_id', true))""")
            op.execute(f'ALTER TABLE {table} ENABLE ROW LEVEL SECURITY')
            op.execute(f'ALTER TABLE {table} FORCE ROW LEVEL SECURITY')


def downgrade():
    raise RuntimeError('Forward-only migration: retain enterprise authentication data')
