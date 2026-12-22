"""Store each organisation's feature flags, owned and row-secured per organisation.

The table is new, so no earlier release reads it and row security can be enforced from the start. A missing row
means the feature is off.
"""
from alembic import op
import sqlalchemy as sa


revision = '0176_organisation_feature_flags'
down_revision = '0175_workspace_input_entries'
branch_labels = depends_on = None
SAFETY_CLASS = 'destructive'


def upgrade():
    op.create_table('organisation_feature_flags',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('revision', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('organisation_id', sa.String(36), sa.ForeignKey('organisations.id'), nullable=False),
        sa.Column('flag_key', sa.String(64), nullable=False),
        sa.Column('enabled', sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column('note', sa.String(200), nullable=True),
        sa.Column('updated_by', sa.String(36), sa.ForeignKey('identities.id'), nullable=True),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint('organisation_id', 'flag_key', name='uq_organisation_feature_flags_organisation_id_flag_key'))
    if op.get_bind().dialect.name == 'postgresql':
        op.execute("""
            CREATE POLICY organisation_owner ON organisation_feature_flags AS PERMISSIVE FOR ALL
            USING (organisation_id = current_setting('rota.organisation_id', true))
            WITH CHECK (organisation_id = current_setting('rota.organisation_id', true))
        """)
        op.execute("ALTER TABLE organisation_feature_flags ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE organisation_feature_flags FORCE ROW LEVEL SECURITY")


def downgrade():
    raise RuntimeError('Forward-only migration: retain organisation feature flags')
