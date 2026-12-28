"""Switch on the row policies of published rotas (0170): the database itself shows a rota only to its organisation.

A transaction that names no organisation sees no workspace, publication, shift, assignment or publication person, and one
that names an organisation sees and writes only that one's. The services of a shift get the same policy here: the guard
that keeps a published duty unchanged (0003) finds the duty's rota through its shift, so without a policy of their own a
transaction that cannot see the shift could change them. Force applies this to the owner of the tables too, so a later
migration that reads or fills one of them must name each organisation in turn.

The background worker names the organisation of its work since v0.1.6. An earlier release reads no rota on this schema and
raises no error, so v0.1.6 or later must be installed before this revision. No row changes. SQLite has no row security.
"""
from alembic import op


revision = '0187_published_rota_row_security'
down_revision = '0186_payment_provider'
branch_labels = depends_on = None
SAFETY_CLASS = 'destructive'


def upgrade():
    if op.get_bind().dialect.name != 'postgresql':
        return
    # All in one transaction: a policy looks at its parent table, up to workspaces.
    op.execute('ALTER TABLE workspaces ENABLE ROW LEVEL SECURITY')
    op.execute('ALTER TABLE workspaces FORCE ROW LEVEL SECURITY')
    op.execute('ALTER TABLE publications ENABLE ROW LEVEL SECURITY')
    op.execute('ALTER TABLE publications FORCE ROW LEVEL SECURITY')
    op.execute('ALTER TABLE shifts ENABLE ROW LEVEL SECURITY')
    op.execute('ALTER TABLE shifts FORCE ROW LEVEL SECURITY')
    op.execute('ALTER TABLE assignments ENABLE ROW LEVEL SECURITY')
    op.execute('ALTER TABLE assignments FORCE ROW LEVEL SECURITY')
    op.execute('ALTER TABLE publication_people ENABLE ROW LEVEL SECURITY')
    op.execute('ALTER TABLE publication_people FORCE ROW LEVEL SECURITY')
    op.execute("""
        CREATE POLICY organisation_owner ON shift_services AS PERMISSIVE FOR ALL
        USING (EXISTS (SELECT 1 FROM shifts s WHERE s.id = shift_services.shift_id))
        WITH CHECK (EXISTS (SELECT 1 FROM shifts s WHERE s.id = shift_services.shift_id))
    """)
    op.execute('ALTER TABLE shift_services ENABLE ROW LEVEL SECURITY')
    op.execute('ALTER TABLE shift_services FORCE ROW LEVEL SECURITY')


def downgrade():
    raise RuntimeError('Forward-only migration: row security on published rotas is removed only by a reviewed forward repair')
