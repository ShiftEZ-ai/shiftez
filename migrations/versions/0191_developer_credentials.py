"""Add tenant and department scoped developer applications and one-way credential versions."""
from alembic import op
import sqlalchemy as sa
revision = '0191_developer_credentials'
down_revision = '0190_org_policy_blueprints'
branch_labels = depends_on = None
SAFETY_CLASS = 'destructive'
DESTRUCTIVE_REVIEWED = 'New tenant-owned tables only; no existing rows are rewritten or deleted.'

def upgrade():
    op.create_table('developer_applications',
        sa.Column('id', sa.String(36), primary_key=True), sa.Column('revision', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('organisation_id', sa.String(36), sa.ForeignKey('organisations.id'), nullable=False),
        sa.Column('department_id', sa.String(36), nullable=False), sa.Column('name', sa.String(160), nullable=False),
        sa.Column('kind', sa.String(20), nullable=False), sa.Column('scopes', sa.JSON(), nullable=False),
        sa.Column('redirect_uris', sa.JSON(), nullable=False), sa.Column('client_id', sa.String(2048), unique=True),
        sa.Column('revoked_at', sa.DateTime(timezone=True)),
        sa.ForeignKeyConstraint(['organisation_id', 'department_id'], ['departments.organisation_id', 'departments.id']),
        sa.UniqueConstraint('organisation_id', 'id', name='uq_developer_applications_org_id'),
        sa.CheckConstraint("kind IN ('api_key','service_token','oauth_client')", name='ck_developer_applications_kind'))
    op.create_index('ix_developer_applications_department_id', 'developer_applications', ['department_id'])
    op.create_table('developer_credential_versions',
        sa.Column('id', sa.String(36), primary_key=True), sa.Column('revision', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False), sa.Column('organisation_id', sa.String(36), nullable=False),
        sa.Column('application_id', sa.String(36), nullable=False), sa.Column('secret_hash', sa.String(64), nullable=False),
        sa.Column('secret_prefix', sa.String(16), nullable=False), sa.Column('expires_at', sa.DateTime(timezone=True)),
        sa.Column('grace_until', sa.DateTime(timezone=True)), sa.Column('revoked_at', sa.DateTime(timezone=True)),
        sa.Column('last_used_at', sa.DateTime(timezone=True)), sa.Column('issued_by', sa.String(36), sa.ForeignKey('identities.id'), nullable=False),
        sa.ForeignKeyConstraint(['organisation_id', 'application_id'], ['developer_applications.organisation_id', 'developer_applications.id']),
        sa.UniqueConstraint('organisation_id', 'id', name='uq_developer_credentials_org_id'),
        sa.CheckConstraint('length(secret_hash) = 64', name='ck_developer_credentials_hash'))
    op.create_index('ix_developer_credential_versions_application_id', 'developer_credential_versions', ['application_id'])
    op.create_index('ix_developer_credential_versions_expires_at', 'developer_credential_versions', ['expires_at'])
    if op.get_bind().dialect.name == 'postgresql':
        for table in ('developer_applications', 'developer_credential_versions'):
            op.execute(f"CREATE POLICY organisation_owner ON {table} AS PERMISSIVE FOR ALL USING (organisation_id = current_setting('rota.organisation_id', true)) WITH CHECK (organisation_id = current_setting('rota.organisation_id', true))")
            op.execute(f'ALTER TABLE {table} ENABLE ROW LEVEL SECURITY')
            op.execute(f'ALTER TABLE {table} FORCE ROW LEVEL SECURITY')

def downgrade():
    raise RuntimeError('Forward-only migration: retain developer credentials')
