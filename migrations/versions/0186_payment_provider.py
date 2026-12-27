"""Add the payment provider's settings and the payment pages opened with it, and keep issued invoices and payments as they are.

Both tables are new and empty, so no earlier release reads them. The settings are platform data; a payment page belongs
to one organisation and is row-secured from the start. No release edits or deletes an invoice or a payment, so refusing it
in the database changes nothing for an earlier one.

Two columns say whether an organisation pays for the days it is paused: the default, which is no, and the choice made for one
pause. An earlier release reads neither and bills those days.
"""
from alembic import op
import sqlalchemy as sa


revision = '0186_payment_provider'
down_revision = '0184_billing_invoices'
branch_labels = depends_on = None
SAFETY_CLASS = 'destructive'
KEPT = ('billing_invoices', 'billing_payments')


def record():
    return (sa.Column('id', sa.String(36), primary_key=True), sa.Column('revision', sa.Integer(), nullable=False),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False))


def upgrade():
    op.create_table('payment_provider_settings', *record(),
        sa.Column('singleton', sa.Boolean(), server_default=sa.true(), nullable=False, unique=True),
        sa.Column('provider', sa.String(32), nullable=False),
        sa.Column('enabled', sa.Boolean(), nullable=False),
        sa.Column('secret_ciphertext', sa.Text(), nullable=False),
        sa.Column('key_hint', sa.String(4), nullable=False),
        sa.Column('live', sa.Boolean(), nullable=False),
        sa.CheckConstraint('singleton', name='ck_payment_provider_settings_singleton'))
    op.create_table('billing_checkouts', *record(),
        sa.Column('organisation_id', sa.String(36), sa.ForeignKey('organisations.id'), nullable=False, index=True),
        sa.Column('provider', sa.String(32), nullable=False),
        sa.Column('live', sa.Boolean(), nullable=False),
        sa.Column('token', sa.String(64), nullable=False, unique=True),
        sa.Column('reference', sa.String(120), nullable=False),
        sa.Column('url', sa.String(2000), nullable=False),
        sa.Column('amount_minor', sa.BigInteger(), nullable=False),
        sa.Column('currency', sa.String(3), nullable=False),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('opened_by', sa.String(36), sa.ForeignKey('identities.id'), nullable=False),
        sa.Column('closed', sa.Boolean(), server_default=sa.false(), nullable=False))
    op.add_column('invoice_settings', sa.Column('bill_paused', sa.Boolean(), server_default=sa.false(), nullable=False))
    op.add_column('organisations', sa.Column('pause_billed', sa.Boolean(), nullable=True))
    bind = op.get_bind()
    if bind.dialect.name == 'sqlite':
        for table in KEPT:
            for action in ('UPDATE', 'DELETE'):
                op.execute(f"CREATE TRIGGER {table}_no_{action.lower()} BEFORE {action} ON {table} "
                           f"BEGIN SELECT RAISE(ABORT, 'immutable {table}'); END")
    else:
        schema = bind.execute(sa.text('SELECT current_schema()')).scalar_one()
        if '$' in schema:
            raise RuntimeError('Schema dollar delimiters are unsupported')
        q = bind.dialect.identifier_preparer.quote_identifier(schema)
        op.execute(f"""CREATE FUNCTION {q}.billing_record_immutable_guard() RETURNS trigger
            LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, pg_temp AS $$
            BEGIN RAISE EXCEPTION 'immutable %', TG_TABLE_NAME; END $$""")
        for table in KEPT:
            op.execute(f"CREATE TRIGGER {table}_guard BEFORE UPDATE OR DELETE ON {q}.{table} "
                       f"FOR EACH ROW EXECUTE FUNCTION {q}.billing_record_immutable_guard()")
        op.execute("""
            CREATE POLICY organisation_owner ON billing_checkouts AS PERMISSIVE FOR ALL
            USING (organisation_id = current_setting('rota.organisation_id', true))
            WITH CHECK (organisation_id = current_setting('rota.organisation_id', true))
        """)
        op.execute("ALTER TABLE billing_checkouts ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE billing_checkouts FORCE ROW LEVEL SECURITY")


def downgrade():
    raise RuntimeError('Forward-only migration: retain the provider settings and payment pages')
