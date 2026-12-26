"""Add private, tenant-scoped cover calls and invitations.

The tables hold a reservation workflow only.  A published rota is changed later by the
existing review and publication path, so a colleague's one-tap response cannot bypass
approval or the final safety check.
"""
import sqlalchemy as sa
from alembic import op

revision = "0182_cover_calls"
down_revision = "0181_organisation_settings"
branch_labels = depends_on = None
SAFETY_CLASS = "destructive"


def _rls(table):
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    owner = ("department_id IN (SELECT id FROM departments WHERE "
             "organisation_id = current_setting('rota.organisation_id', true))")
    op.execute(f"CREATE POLICY organisation_owner ON {table} AS PERMISSIVE FOR ALL USING ({owner}) WITH CHECK ({owner})")
    op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")


def upgrade():
    op.create_table(
        "cover_calls",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("department_id", sa.String(36), sa.ForeignKey("departments.id"), nullable=False),
        sa.Column("publication_id", sa.String(36), sa.ForeignKey("publications.id"), nullable=False),
        sa.Column("assignment_id", sa.String(36), sa.ForeignKey("assignments.id"), nullable=False),
        sa.Column("duty_lineage_id", sa.String(36), nullable=False),
        sa.Column("seat_key", sa.String(80), nullable=False),
        sa.Column("seat_person_id", sa.String(36), sa.ForeignKey("people.id")),
        sa.Column("seat_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("seat_end", sa.DateTime(timezone=True), nullable=False),
        sa.Column("counts_as_overtime", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("plan", sa.JSON(), nullable=False, server_default="{}"),
        sa.Column("status", sa.String(16), nullable=False, server_default="open"),
        sa.Column("taken_by_person_id", sa.String(36), sa.ForeignKey("people.id")),
        sa.Column("taken_by_id", sa.String(36), sa.ForeignKey("identities.id")),
        sa.Column("taken_at", sa.DateTime(timezone=True)),
        sa.Column("workspace_id", sa.String(36), sa.ForeignKey("workspaces.id")),
        sa.Column("expected_content_hash", sa.String(64)),
        sa.Column("result_publication_id", sa.String(36), sa.ForeignKey("publications.id")),
        sa.Column("started_by", sa.String(36), sa.ForeignKey("identities.id"), nullable=False),
        sa.Column("stop_code", sa.String(40)),
        sa.CheckConstraint("status IN ('open','taken','reviewing','filled','unfilled','stopped')"),
    )
    op.create_index("ix_cover_calls_department_next", "cover_calls", ["department_id", "status", "seat_start"])
    op.create_index("uq_cover_calls_open_seat", "cover_calls", ["department_id", "duty_lineage_id", "seat_key"], unique=True,
                   postgresql_where=sa.text("status IN ('open','taken','reviewing')"),
                   sqlite_where=sa.text("status IN ('open','taken','reviewing')"))
    op.create_table(
        "cover_invites",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("department_id", sa.String(36), sa.ForeignKey("departments.id"), nullable=False),
        sa.Column("call_id", sa.String(36), sa.ForeignKey("cover_calls.id", ondelete="CASCADE"), nullable=False),
        sa.Column("person_id", sa.String(36), sa.ForeignKey("people.id"), nullable=False),
        sa.Column("step", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("rank", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("reasons", sa.JSON(), nullable=False, server_default="[]"),
        sa.Column("state", sa.String(16), nullable=False, server_default="asked"),
        sa.Column("notify_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("replied_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("call_id", "person_id"),
        sa.CheckConstraint("state IN ('asked','declined','standby','taken','lapsed')"),
    )
    op.create_index("ix_cover_invites_person_state", "cover_invites", ["department_id", "person_id", "state"])
    op.create_index("uq_cover_invites_taken", "cover_invites", ["call_id"], unique=True,
                   postgresql_where=sa.text("state = 'taken'"), sqlite_where=sa.text("state = 'taken'"))
    _rls("cover_calls")
    _rls("cover_invites")


def downgrade():
    raise RuntimeError("Forward-only migration: retain cover reservation evidence")
