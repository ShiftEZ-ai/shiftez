"""Add plans, each organisation's subscription and the billing role.

Both tables are new, so no earlier release reads them. A plan is platform data; a subscription belongs to one
organisation and is row-secured from the start. The role check is only widened: no stored binding changes, and nobody is
given the new role.
"""
import re

from alembic import op
import sqlalchemy as sa


revision = '0182_billing_plans'
down_revision = '0181_organisation_settings'
branch_labels = depends_on = None
SAFETY_CLASS = 'destructive'

ROLES = ("staff", "coordinator", "approver", "credentialer", "admin", "auditor", "programme_lead",
         "operator", "installation_admin", "billing")


def widen_roles(connection):
    table = sa.Table("role_bindings", sa.MetaData(), autoload_with=connection)
    check, = (constraint for constraint in table.constraints if isinstance(constraint, sa.CheckConstraint)
              and re.match(r'^\(*"?role\b', str(constraint.sqltext).strip()))
    if all(f"'{role}'" in str(check.sqltext) for role in ROLES):
        return
    name = check.name or "ck_role_bindings_role"
    check.name = name
    with op.batch_alter_table(table.name, copy_from=table) as batch:
        batch.drop_constraint(name, type_="check")
        batch.create_check_constraint(name, "role IN (" + ",".join(f"'{role}'" for role in ROLES) + ")")


def upgrade():
    op.create_table('billing_plans',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('revision', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('name', sa.String(160), nullable=False),
        sa.Column('description', sa.String(300), server_default='', nullable=False),
        sa.Column('currency', sa.String(3), nullable=False),
        sa.Column('interval', sa.String(8), nullable=False),
        sa.Column('price_minor', sa.Integer(), nullable=False),
        sa.Column('person_price_minor', sa.Integer(), server_default='0', nullable=False),
        sa.Column('trial_days', sa.Integer(), server_default='0', nullable=False),
        sa.Column('limits', sa.JSON(), server_default='{}', nullable=False),
        sa.Column('available', sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.CheckConstraint("interval IN ('month','year')", name='ck_billing_plans_interval'),
        sa.CheckConstraint('price_minor >= 0 AND person_price_minor >= 0 AND trial_days >= 0',
                           name='ck_billing_plans_amounts'))
    op.create_table('organisation_subscriptions',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('revision', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('organisation_id', sa.String(36), sa.ForeignKey('organisations.id'), nullable=False, unique=True),
        sa.Column('plan_id', sa.String(36), sa.ForeignKey('billing_plans.id'), nullable=False),
        sa.Column('terms', sa.JSON(), nullable=False),
        sa.Column('started_on', sa.Date(), nullable=False),
        sa.Column('trial_ends_on', sa.Date(), nullable=True),
        sa.Column('activated_on', sa.Date(), nullable=True),
        sa.Column('ends_on', sa.Date(), nullable=True),
        sa.CheckConstraint('trial_ends_on IS NOT NULL OR activated_on IS NOT NULL',
                           name='ck_organisation_subscriptions_state'))
    connection = op.get_bind()
    widen_roles(connection)
    if connection.dialect.name == 'postgresql':
        op.execute("""
            CREATE POLICY organisation_owner ON organisation_subscriptions AS PERMISSIVE FOR ALL
            USING (organisation_id = current_setting('rota.organisation_id', true))
            WITH CHECK (organisation_id = current_setting('rota.organisation_id', true))
        """)
        op.execute("ALTER TABLE organisation_subscriptions ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE organisation_subscriptions FORCE ROW LEVEL SECURITY")


def downgrade():
    raise RuntimeError('Forward-only migration: retain plans and subscriptions')
