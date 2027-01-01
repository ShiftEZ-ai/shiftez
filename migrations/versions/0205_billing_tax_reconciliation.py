"""Add the tenant adjustment ledger. Issued invoices already freeze the buyer's address and tax number."""
from alembic import op
import sqlalchemy as sa


revision = '0205_billing_tax_reconciliation'
down_revision = '0199_hierarchical_settings'
branch_labels = depends_on = None
SAFETY_CLASS = 'destructive'
DESTRUCTIVE_REVIEWED = ('Only the new empty ledger gains row security and immutable triggers. '
                        'Existing records are unchanged. Roll forward retaining all adjustments.')


def upgrade():
    op.create_table('billing_adjustments',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('revision', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('organisation_id', sa.String(36), sa.ForeignKey('organisations.id'), nullable=False),
        sa.Column('kind', sa.String(16), nullable=False),
        sa.Column('issued_on', sa.Date(), nullable=False),
        sa.Column('amount_minor', sa.BigInteger(), nullable=False),
        sa.Column('currency', sa.String(3), nullable=False),
        sa.Column('reference', sa.String(120), nullable=False),
        sa.Column('reason', sa.String(500), nullable=False),
        sa.UniqueConstraint('organisation_id', 'reference', name='uq_billing_adjustments_organisation_reference'),
        sa.CheckConstraint("kind IN ('credit_note', 'adjustment')", name='ck_billing_adjustments_kind'),
        sa.CheckConstraint("amount_minor <> 0 AND (kind <> 'credit_note' OR amount_minor < 0)",
                           name='ck_billing_adjustments_amount'),
        sa.CheckConstraint("reference = trim(reference) AND length(reference) BETWEEN 1 AND 120",
                           name='ck_billing_adjustments_reference'))
    if op.get_bind().dialect.name == 'sqlite':
        # REPLACE can implicitly delete a conflicting row without firing a DELETE trigger.
        op.execute("""CREATE TRIGGER billing_adjustments_no_replace BEFORE INSERT ON billing_adjustments
            WHEN EXISTS (SELECT 1 FROM billing_adjustments WHERE id = NEW.id OR
                         (organisation_id = NEW.organisation_id AND reference = NEW.reference))
            BEGIN SELECT RAISE(ABORT, 'immutable billing_adjustments'); END""")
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
    raise RuntimeError('Forward-only migration: retain billing adjustments')
