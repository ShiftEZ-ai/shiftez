"""Add invoices, payments, billing details and the invoice settings.

All four tables are new and empty, so no earlier release reads them. The settings are platform data; the other three
belong to one organisation and are row-secured from the start. The subscription gains a counter with a default and
an empty date.
"""
from alembic import op
import sqlalchemy as sa


revision = '0184_billing_invoices'
down_revision = '0183_releases_and_rollouts'
branch_labels = depends_on = None
SAFETY_CLASS = 'destructive'

OWNED = ('billing_details', 'billing_invoices', 'billing_payments')


def record():
    return (sa.Column('id', sa.String(36), primary_key=True), sa.Column('revision', sa.Integer(), nullable=False),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False))


def owner(**options):
    return sa.Column('organisation_id', sa.String(36), sa.ForeignKey('organisations.id'), nullable=False, **options)


def party():
    return (sa.Column('name', sa.String(160), nullable=False), sa.Column('address', sa.String(500), nullable=False),
            sa.Column('tax_number', sa.String(40), nullable=False))


def upgrade():
    op.add_column('organisation_subscriptions', sa.Column('agreement', sa.Integer(), server_default='0', nullable=False))
    op.add_column('organisation_subscriptions', sa.Column('invoiced_until', sa.Date()))
    op.create_table('invoice_settings', *record(),
        sa.Column('singleton', sa.Boolean(), server_default=sa.true(), nullable=False, unique=True), *party(),
        sa.Column('tax_name', sa.String(20), nullable=False),
        sa.Column('tax_rate_bp', sa.Integer(), nullable=False),
        sa.Column('due_days', sa.Integer(), nullable=False),
        sa.Column('number_prefix', sa.String(12), nullable=False),
        sa.Column('next_number', sa.Integer(), server_default='1', nullable=False),
        sa.CheckConstraint('singleton', name='ck_invoice_settings_singleton'))
    op.create_table('billing_details', *record(), owner(unique=True), *party())
    op.create_table('billing_invoices', *record(), owner(),
        sa.Column('number', sa.String(32), nullable=False, unique=True),
        sa.Column('agreement', sa.Integer(), nullable=False),
        sa.Column('period_starts_on', sa.Date(), nullable=False),
        sa.Column('period_ends_on', sa.Date(), nullable=False),
        sa.Column('issued_on', sa.Date(), nullable=False),
        sa.Column('due_on', sa.Date(), nullable=False),
        sa.Column('currency', sa.String(3), nullable=False),
        sa.Column('lines', sa.JSON(), nullable=False),
        sa.Column('subtotal_minor', sa.BigInteger(), nullable=False),
        sa.Column('tax_name', sa.String(20), nullable=False),
        sa.Column('taxes', sa.JSON(), nullable=False),
        sa.Column('tax_minor', sa.BigInteger(), nullable=False),
        sa.Column('total_minor', sa.BigInteger(), nullable=False),
        sa.Column('seller', sa.JSON(), nullable=False),
        sa.Column('buyer', sa.JSON(), nullable=False),
        sa.UniqueConstraint('organisation_id', 'agreement', 'period_starts_on',
                            name='uq_billing_invoices_organisation_id_agreement_period_starts_on'))
    op.create_table('billing_payments', *record(), owner(),
        sa.Column('received_on', sa.Date(), nullable=False),
        sa.Column('amount_minor', sa.BigInteger(), nullable=False),
        sa.Column('source', sa.String(32), nullable=False),
        sa.Column('reference', sa.String(120), nullable=False),
        sa.UniqueConstraint('organisation_id', 'source', 'reference',
                            name='uq_billing_payments_organisation_id_source_reference'),
        sa.CheckConstraint('amount_minor <> 0', name='ck_billing_payments_amount'))
    if op.get_bind().dialect.name == 'postgresql':
        for table in OWNED:
            op.execute(f"""
                CREATE POLICY organisation_owner ON {table} AS PERMISSIVE FOR ALL
                USING (organisation_id = current_setting('rota.organisation_id', true))
                WITH CHECK (organisation_id = current_setting('rota.organisation_id', true))
            """)
            op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
            op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")


def downgrade():
    raise RuntimeError('Forward-only migration: retain invoices and payments')
