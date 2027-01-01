"""Add private, tenant-scoped cover calls and invitations."""
import sqlalchemy as sa
from alembic import op

revision = "0214_cover_calls"
down_revision = "0199_hierarchical_settings"
branch_labels = depends_on = None
SAFETY_CLASS = "additive"


def upgrade():
    op.create_table(
        "cover_calls",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("organisation_id", sa.String(36), nullable=False),
        sa.Column("department_id", sa.String(36), sa.ForeignKey("departments.id"), nullable=False),
        sa.ForeignKeyConstraint(["organisation_id", "department_id"], ["departments.organisation_id", "departments.id"]),
        sa.Column("publication_id", sa.String(36), nullable=False),
        sa.Column("assignment_id", sa.String(36), sa.ForeignKey("assignments.id"), nullable=False),
        sa.Column("duty_lineage_id", sa.String(36), nullable=False),
        sa.Column("duty_day", sa.Date(), nullable=False),
        sa.Column("seat_person_id", sa.String(36), nullable=False),
        sa.Column("seat_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("seat_end", sa.DateTime(timezone=True), nullable=False),
        sa.Column("counts_as_overtime", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("expected_content_hash", sa.String(64), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="open"),
        sa.Column("started_by", sa.String(36), sa.ForeignKey("identities.id"), nullable=False),
        sa.Column("starter_person_id", sa.String(36)),
        sa.Column("taken_by_person_id", sa.String(36)),
        sa.Column("taken_by_id", sa.String(36), sa.ForeignKey("identities.id")),
        sa.Column("taken_at", sa.DateTime(timezone=True)),
        sa.Column("approved_by", sa.String(36), sa.ForeignKey("identities.id")),
        sa.Column("approved_at", sa.DateTime(timezone=True)),
        sa.ForeignKeyConstraint(["department_id", "publication_id"], ["publications.department_id", "publications.id"]),
        sa.ForeignKeyConstraint(["organisation_id", "seat_person_id"], ["people.organisation_id", "people.id"]),
        sa.ForeignKeyConstraint(["organisation_id", "starter_person_id"], ["people.organisation_id", "people.id"]),
        sa.ForeignKeyConstraint(["organisation_id", "taken_by_person_id"], ["people.organisation_id", "people.id"]),
        sa.UniqueConstraint("department_id", "id"),
        sa.CheckConstraint("status IN ('open','reviewing','approved','stopped')"),
    )
    op.create_index("ix_cover_calls_department_next", "cover_calls", ["department_id", "status", "seat_start"])
    op.execute("CREATE UNIQUE INDEX uq_cover_calls_open_seat ON cover_calls "
               "(publication_id, assignment_id) WHERE status != 'stopped'")
    op.create_table(
        "cover_invites",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("organisation_id", sa.String(36), nullable=False),
        sa.Column("department_id", sa.String(36), sa.ForeignKey("departments.id"), nullable=False),
        sa.ForeignKeyConstraint(["organisation_id", "department_id"], ["departments.organisation_id", "departments.id"]),
        sa.Column("call_id", sa.String(36), nullable=False),
        sa.Column("person_id", sa.String(36), nullable=False),
        sa.Column("state", sa.String(16), nullable=False, server_default="asked"),
        sa.Column("replied_at", sa.DateTime(timezone=True)),
        sa.ForeignKeyConstraint(["department_id", "call_id"], ["cover_calls.department_id", "cover_calls.id"]),
        sa.ForeignKeyConstraint(["organisation_id", "person_id"], ["people.organisation_id", "people.id"]),
        sa.UniqueConstraint("call_id", "person_id"),
        sa.CheckConstraint("state IN ('asked','declined','taken','lapsed')"),
    )
    op.create_index("ix_cover_invites_person_state", "cover_invites", ["department_id", "person_id", "state"])
    op.execute("CREATE UNIQUE INDEX uq_cover_invites_taken ON cover_invites (call_id) WHERE state = 'taken'")
    op.create_index("ix_cover_calls_department_id", "cover_calls", ["department_id"])
    if op.get_bind().dialect.name == "postgresql":
        op.execute(
            "CREATE POLICY organisation_owner ON cover_calls AS PERMISSIVE FOR ALL "
            "USING (organisation_id = current_setting('rota.organisation_id', true)) "
            "WITH CHECK (organisation_id = current_setting('rota.organisation_id', true))"
        )
        op.execute("ALTER TABLE cover_calls ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE cover_calls FORCE ROW LEVEL SECURITY")
    op.create_index("ix_cover_invites_department_id", "cover_invites", ["department_id"])
    if op.get_bind().dialect.name == "postgresql":
        op.execute(
            "CREATE POLICY organisation_owner ON cover_invites AS PERMISSIVE FOR ALL "
            "USING (organisation_id = current_setting('rota.organisation_id', true)) "
            "WITH CHECK (organisation_id = current_setting('rota.organisation_id', true))"
        )
        op.execute("ALTER TABLE cover_invites ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE cover_invites FORCE ROW LEVEL SECURITY")


def downgrade():
    raise RuntimeError("Forward-only migration: retain cover reservation evidence")
