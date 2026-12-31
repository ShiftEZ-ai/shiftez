"""Persist tenant-scoped absence closure decisions for individual capacity slots."""
from alembic import op
import sqlalchemy as sa


revision = "0196_capacity_slot_closures"
down_revision = "0195_request_leave_provenance"
branch_labels = depends_on = None
SAFETY_CLASS = "destructive"
DESTRUCTIVE_REVIEWED = ("Creates an empty organisation-owned capacity-slot absence closure table, adds tenant-bound lookup indexes and forced RLS, and preserves all existing rows and columns. Forward-only recovery retains the new relation.")


def upgrade():
    # Composite tenant keys make cross-organisation references impossible even
    # when a caller supplies a valid UUID from another tenant. 0193 already made
    # (department_id, id) unique on services. A session is named by its id alone:
    # a unique (workspace_id, id) would displace ix_shifts_workspace_id in the
    # hot read plans, and only the scoped service writes this link.
    op.create_index("uq_workspaces_department_id_id", "workspaces", ["department_id", "id"], unique=True)
    op.create_table(
        "capacity_slot_absence_closures",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("organisation_id", sa.String(36), nullable=False),
        sa.Column("department_id", sa.String(36), nullable=False),
        sa.Column("workspace_id", sa.String(36), nullable=False),
        sa.Column("shift_id", sa.String(36), nullable=False),
        sa.Column("service_id", sa.String(36), nullable=True),
        sa.Column("person_id", sa.String(36), nullable=True),
        sa.Column("capacity_slot_key", sa.String(160), nullable=True),
        sa.Column("closure_scope", sa.String(24), nullable=False),
        sa.Column("reason", sa.String(500), nullable=False),
        sa.Column("source_leave_id", sa.String(36), nullable=True),
        sa.Column("effective_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("effective_end", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="active"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["organisation_id"], ["organisations.id"],
                                name="fk_capacity_slot_closures_organisation"),
        sa.ForeignKeyConstraint(["workspace_id"], ["workspaces.id"],
                                name="fk_capacity_slot_closures_workspace"),
        sa.ForeignKeyConstraint(["department_id", "workspace_id"],
                                ["workspaces.department_id", "workspaces.id"],
                                name="fk_capacity_slot_closures_workspace_department"),
        sa.ForeignKeyConstraint(["organisation_id", "department_id"],
                                ["departments.organisation_id", "departments.id"],
                                name="fk_capacity_slot_closures_department"),
        sa.ForeignKeyConstraint(["shift_id"], ["shifts.id"], ondelete="CASCADE",
                                name="fk_capacity_slot_closures_shift"),
        sa.ForeignKeyConstraint(["service_id"], ["services.id"],
                                name="fk_capacity_slot_closures_service"),
        sa.ForeignKeyConstraint(["department_id", "service_id"],
                                ["services.department_id", "services.id"],
                                name="fk_capacity_slot_closures_service_department"),
        sa.ForeignKeyConstraint(["organisation_id", "person_id"],
                                ["people.organisation_id", "people.id"],
                                name="fk_capacity_slot_closures_person"),
        sa.CheckConstraint("closure_scope IN ('whole_session','person_capacity')",
                           name="ck_capacity_slot_closures_scope"),
        sa.CheckConstraint("status IN ('active','ended','superseded')",
                           name="ck_capacity_slot_closures_status"),
        sa.CheckConstraint("effective_end > effective_start",
                           name="ck_capacity_slot_closures_interval"),
        sa.CheckConstraint("person_id IS NOT NULL OR capacity_slot_key IS NOT NULL",
                           name="ck_capacity_slot_closures_target"),
    )
    op.create_index("ix_capacity_slot_closures_shift", "capacity_slot_absence_closures",
                    ["shift_id", "effective_start"])
    op.create_index("ix_capacity_slot_closures_workspace", "capacity_slot_absence_closures",
                    ["workspace_id", "effective_start"])
    op.create_index("ix_capacity_slot_closures_org_person", "capacity_slot_absence_closures",
                    ["organisation_id", "person_id", "status"])
    if op.get_bind().dialect.name == "postgresql":
        op.execute("""
            CREATE POLICY organisation_owner ON capacity_slot_absence_closures AS PERMISSIVE FOR ALL
            USING (organisation_id = current_setting('rota.organisation_id', true))
            WITH CHECK (organisation_id = current_setting('rota.organisation_id', true))
        """)
        op.execute("ALTER TABLE capacity_slot_absence_closures ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE capacity_slot_absence_closures FORCE ROW LEVEL SECURITY")


def downgrade():
    raise RuntimeError("Forward-only migration: retain capacity-slot absence closure evidence")
