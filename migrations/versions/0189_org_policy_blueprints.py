"""Add organisation policy blueprints and tenant-scoped adoption provenance."""
from alembic import op
import sqlalchemy as sa

revision = '0189_org_policy_blueprints'
down_revision = '0188_org_compliance_floors'
branch_labels = depends_on = None
SAFETY_CLASS = 'additive'


def upgrade():
    op.create_table(
        'organisation_policy_blueprints',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('organisation_id', sa.String(36), sa.ForeignKey('organisations.id'), nullable=False),
        sa.Column('name', sa.String(160), nullable=False),
        sa.Column('description', sa.String(500), nullable=False, server_default=''),
        sa.Column('rule_kind', sa.String(40), nullable=False),
        sa.Column('definition_json', sa.JSON(), nullable=False),
        sa.Column('status', sa.String(16), nullable=False, server_default='draft'),
        sa.Column('revision', sa.Integer(), nullable=False, server_default='1'),
        sa.Column('content_hash', sa.String(64), nullable=False),
        sa.Column('published_revision', sa.Integer(), nullable=True),
        sa.Column('published_content_hash', sa.String(64), nullable=True),
        sa.Column('created_by', sa.String(36), sa.ForeignKey('identities.id'), nullable=False),
        sa.Column('updated_by', sa.String(36), sa.ForeignKey('identities.id'), nullable=False),
        sa.Column('published_by', sa.String(36), sa.ForeignKey('identities.id'), nullable=True),
        sa.Column('published_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('archived_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint('organisation_id', 'id', name='uq_org_policy_blueprints_org_id'),
        sa.CheckConstraint("status IN ('draft','published','archived')", name='ck_org_policy_blueprints_status'),
        sa.CheckConstraint('revision >= 1', name='ck_org_policy_blueprints_revision'),
    )
    op.create_index('ix_org_policy_blueprints_org_status', 'organisation_policy_blueprints',
                    ['organisation_id', 'status', 'name'])
    op.create_index('uq_policies_department_id_id', 'policies', ['department_id', 'id'], unique=True)
    op.create_table(
        'policy_blueprint_adoptions',
        sa.Column('policy_id', sa.String(36), primary_key=True),
        sa.Column('organisation_id', sa.String(36), sa.ForeignKey('organisations.id'), nullable=False),
        sa.Column('department_id', sa.String(36), sa.ForeignKey('departments.id'), nullable=False),
        sa.Column('blueprint_id', sa.String(36), nullable=False),
        sa.Column('blueprint_revision', sa.Integer(), nullable=False),
        sa.Column('blueprint_content_hash', sa.String(64), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint('organisation_id', 'department_id', 'policy_id',
                            name='uq_policy_blueprint_adoptions_org_dept_policy'),
        sa.ForeignKeyConstraint(['organisation_id', 'department_id'],
                                ['departments.organisation_id', 'departments.id'],
                                name='fk_policy_blueprint_adoptions_department'),
        sa.ForeignKeyConstraint(['department_id', 'policy_id'],
                                ['policies.department_id', 'policies.id'],
                                ondelete='CASCADE', name='fk_policy_blueprint_adoptions_policy'),
        sa.ForeignKeyConstraint(['organisation_id', 'blueprint_id'],
                                ['organisation_policy_blueprints.organisation_id', 'organisation_policy_blueprints.id'],
                                ondelete='CASCADE', name='fk_policy_blueprint_adoptions_blueprint'),
        sa.CheckConstraint('blueprint_revision >= 1', name='ck_policy_blueprint_adoptions_revision'),
    )
    op.create_index('ix_policy_blueprint_adoptions_organisation_id', 'policy_blueprint_adoptions', ['organisation_id'])
    op.create_index('ix_policy_blueprint_adoptions_department_id', 'policy_blueprint_adoptions', ['department_id'])
    op.create_index('ix_policy_blueprint_adoptions_dept_blueprint', 'policy_blueprint_adoptions',
                    ['department_id', 'blueprint_id'])
    if op.get_bind().dialect.name == 'postgresql':
        op.execute("""
            CREATE POLICY organisation_owner ON organisation_policy_blueprints AS PERMISSIVE FOR ALL
            USING (organisation_id = current_setting('rota.organisation_id', true))
            WITH CHECK (organisation_id = current_setting('rota.organisation_id', true))
        """)
        op.execute('ALTER TABLE organisation_policy_blueprints ENABLE ROW LEVEL SECURITY')
        op.execute('ALTER TABLE organisation_policy_blueprints FORCE ROW LEVEL SECURITY')
        op.execute("""
            CREATE POLICY organisation_owner ON policy_blueprint_adoptions AS PERMISSIVE FOR ALL
            USING (organisation_id = current_setting('rota.organisation_id', true)
                   AND department_id IN (SELECT id FROM departments
                                         WHERE organisation_id = current_setting('rota.organisation_id', true)))
            WITH CHECK (organisation_id = current_setting('rota.organisation_id', true)
                        AND department_id IN (SELECT id FROM departments
                                              WHERE organisation_id = current_setting('rota.organisation_id', true)))
        """)
        op.execute('ALTER TABLE policy_blueprint_adoptions ENABLE ROW LEVEL SECURITY')
        op.execute('ALTER TABLE policy_blueprint_adoptions FORCE ROW LEVEL SECURITY')


def downgrade():
    raise RuntimeError('Forward-only migration: retain organisation policy blueprints')
