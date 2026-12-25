"""Store the settings each organisation changed from their defaults, owned and row-secured per organisation.

The table is new, so no earlier release reads it and row security can be enforced from the start. A missing row, like a
missing key, means the default, so nothing is filled in.
"""
from alembic import op
import sqlalchemy as sa


revision = '0181_organisation_settings'
down_revision = '0180_organisation_pause'
branch_labels = depends_on = None
SAFETY_CLASS = 'destructive'


def upgrade():
    op.create_table('organisation_settings',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('revision', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('organisation_id', sa.String(36), sa.ForeignKey('organisations.id'), nullable=False, unique=True),
        sa.Column('values', sa.JSON(), server_default='{}', nullable=False))
    if op.get_bind().dialect.name == 'postgresql':
        op.execute("""
            CREATE POLICY organisation_owner ON organisation_settings AS PERMISSIVE FOR ALL
            USING (organisation_id = current_setting('rota.organisation_id', true))
            WITH CHECK (organisation_id = current_setting('rota.organisation_id', true))
        """)
        op.execute("ALTER TABLE organisation_settings ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE organisation_settings FORCE ROW LEVEL SECURITY")


def downgrade():
    raise RuntimeError('Forward-only migration: retain organisation settings')
