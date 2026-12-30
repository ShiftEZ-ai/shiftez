"""Add immutable tax identity snapshots and the tenant billing adjustment ledger.

The invoice columns are nullable for expand/contract compatibility with invoices issued by earlier releases. New
invoices always populate them from the billing details snapshot. Adjustments are tenant-owned, idempotent by reference,
and protected from updates and deletes so reconciliation can explain every correction.
"""
from alembic import op
import sqlalchemy as sa


revision = '0191_billing_tax_reconciliation'
down_revision = '0190_org_policy_blueprints'
branch_labels = depends_on = None
SAFETY_CLASS = 'destructive'
DESTRUCTIVE_REVIEWED = ('Adds nullable invoice snapshots and a new tenant-scoped append-only adjustment ledger; '
                        'existing invoice and payment rows remain readable and unchanged.')


def _record():
    return (sa.Column('id', sa.String(36), primary_key=True), sa.Column('revision', sa.Integer(), nullable=False),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False))


def upgrade():
    op.add_column('billing_invoices', sa.Column('billing_address', sa.String(500), nullable=True))
    op.add_column('billing_invoices', sa.Column('vat_tax_id', sa.String(40), nullable=True))
    op.create_table('billing_adjustments', *_record(),
        sa.Column('organisation_id', sa.String(36), sa.ForeignKey('organisations.id'), nullable=False),
        sa.Column('kind', sa.String(16), nullable=False),
        sa.Column('issued_on', sa.Date(), nullable=False),
        sa.Column('amount_minor', sa.BigInteger(), nullable=False),
        sa.Column('currency', sa.String(3), nullable=False),
        sa.Column('reference', sa.String(120), nullable=False),
        sa.Column('reason', sa.String(1000), nullable=False),
        sa.UniqueConstraint('organisation_id', 'kind', 'reference',
                            name='uq_billing_adjustments_organisation_kind_reference'),
        sa.CheckConstraint("kind IN ('credit_note', 'adjustment')", name='ck_billing_adjustments_kind'),
        sa.CheckConstraint('amount_minor <> 0', name='ck_billing_adjustments_amount'))
    bind = op.get_bind()
    if bind.dialect.name == 'sqlite':
        for action in ('UPDATE', 'DELETE'):
            op.execute(f"CREATE TRIGGER billing_adjustments_no_{action.lower()} BEFORE {action} ON billing_adjustments "
                       f"BEGIN SELECT RAISE(ABORT, 'immutable billing_adjustments'); END")
    else:
        op.execute("""
            CREATE POLICY organisation_owner ON billing_adjustments AS PERMISSIVE FOR ALL
            USING (organisation_id = current_setting('rota.organisation_id', true))
            WITH CHECK (organisation_id = current_setting('rota.organisation_id', true))
        """)
        op.execute("ALTER TABLE billing_adjustments ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE billing_adjustments FORCE ROW LEVEL SECURITY")
        op.execute("""CREATE TRIGGER billing_adjustments_guard BEFORE UPDATE OR DELETE ON billing_adjustments
            FOR EACH ROW EXECUTE FUNCTION billing_record_immutable_guard()""")


def downgrade():
    raise RuntimeError('Forward-only migration: retain billing tax snapshots and adjustment ledger')
