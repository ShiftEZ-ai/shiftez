"""Move person test classifications into an organisation-owned relation."""
from alembic import op
import sqlalchemy as sa


revision = '0173_person_test_classification'
down_revision = '0172_test_classification'
branch_labels = depends_on = None
SAFETY_CLASS = 'destructive'


def upgrade():
    op.create_table('person_test_classifications',
        sa.Column('organisation_id', sa.String(36), nullable=False),
        sa.Column('person_id', sa.String(36), primary_key=True),
        sa.UniqueConstraint('person_id'),
        sa.ForeignKeyConstraint(['organisation_id', 'person_id'], ['people.organisation_id', 'people.id'],
                                ondelete='CASCADE'))
    op.execute(
        "INSERT INTO person_test_classifications (organisation_id, person_id) "
        "SELECT people.organisation_id, people.id FROM test_classifications "
        "JOIN people ON people.id = test_classifications.person_id "
        "ON CONFLICT (person_id) DO NOTHING"
    )
    if op.get_bind().dialect.name == 'postgresql':
        op.execute("""
            CREATE POLICY organisation_owner ON person_test_classifications AS PERMISSIVE FOR ALL
            USING (organisation_id = current_setting('rota.organisation_id', true))
            WITH CHECK (organisation_id = current_setting('rota.organisation_id', true))
        """)
        op.execute("ALTER TABLE person_test_classifications ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE person_test_classifications FORCE ROW LEVEL SECURITY")


def downgrade():
    raise RuntimeError('Forward-only migration: retain explicit person test classifications')
