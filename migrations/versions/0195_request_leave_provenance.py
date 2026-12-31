"""Add durable provenance and dated lifecycle state to request/leave records."""
from alembic import op
import sqlalchemy as sa

revision = "0195_request_leave_provenance"
down_revision = "0194_bulk_jobs"
branch_labels = depends_on = None
SAFETY_CLASS = "destructive"
DESTRUCTIVE_REVIEWED = (
    "Adds nullable/defaulted provenance and lifecycle columns, status checks, lookup indexes, and a composite "
    "department/import-batch foreign key, and widens the request status check to the two new states. Existing "
    "request and availability rows remain unchanged. SQLite batch recreation restores insertion-order triggers "
    "and PostgreSQL keeps tenant-scoped referential integrity."
)

_SOURCE_KINDS = "'manual','import','roster_feed','api','unresolved_source'"
_CATEGORIES = "'request','leave','break','absence','availability'"


def _sqlite() -> bool:
    return op.get_context().dialect.name == "sqlite"


def _add_columns(table: str, *, availability: bool) -> None:
    status_default = "approved" if availability else "submitted"
    category_default = "leave" if availability else "request"
    status_values = "'approved','unresolved','retired'" if availability else "'submitted','approved','rejected','withdrawn','unresolved','retired'"
    existing_checks = [sa.CheckConstraint('"end" > start')]
    if availability:
        existing_checks.append(sa.CheckConstraint("kind IN ('recorded_leave','approved_leave','actual_absence','external_commitment','protected_time','off_duty')"))
    with op.batch_alter_table(
        table,
        recreate="always" if _sqlite() else "auto",
        table_args=tuple(existing_checks),
    ) as batch:
        batch.add_column(sa.Column("source_kind", sa.String(32), nullable=False, server_default="manual"))
        batch.add_column(sa.Column("source_ref", sa.String(500), nullable=True))
        batch.add_column(sa.Column("import_batch_id", sa.String(36), nullable=True))
        batch.add_column(sa.Column("import_row_no", sa.Integer, nullable=True))
        batch.add_column(sa.Column("category", sa.String(32), nullable=False, server_default=category_default))
        batch.add_column(sa.Column("effective_from", sa.DateTime(timezone=True), nullable=True))
        batch.add_column(sa.Column("effective_until", sa.DateTime(timezone=True), nullable=True))
        if availability:
            batch.add_column(sa.Column("status", sa.String(24), nullable=False, server_default=status_default))
        elif not _sqlite():
            # The first schema's unnamed check knows neither unresolved nor retired; SQLite's copy leaves it behind.
            batch.drop_constraint("requests_status_check", type_="check")
        batch.add_column(sa.Column("unresolved", sa.Boolean, nullable=False, server_default=sa.false()))
        batch.create_foreign_key(
            f"fk_{table}_import_batch_department",
            "import_batches",
            ["department_id", "import_batch_id"],
            ["department_id", "id"],
        )
        batch.create_check_constraint(
            f"ck_{table}_provenance_source_kind",
            f"source_kind IN ({_SOURCE_KINDS})",
        )
        batch.create_check_constraint(
            f"ck_{table}_provenance_category",
            f"category IN ({_CATEGORIES})",
        )
        batch.create_check_constraint(
            f"ck_{table}_provenance_status",
            f"status IN ({status_values})",
        )
        batch.create_check_constraint(
            f"ck_{table}_effective_interval",
            "effective_until IS NULL OR effective_from IS NULL OR effective_until > effective_from",
        )
        batch.create_check_constraint(
            f"ck_{table}_import_row_no",
            "import_row_no IS NULL OR import_row_no >= 0",
        )
        batch.create_check_constraint(
            f"ck_{table}_unresolved_status",
            "NOT unresolved OR status = 'unresolved'",
        )


def _restore_insertion_triggers() -> None:
    if _sqlite():
        op.execute("""CREATE TRIGGER availability_insertion_order
                     AFTER INSERT ON availability
                     BEGIN
                         INSERT INTO record_insertions (table_name, record_id)
                         VALUES ('availability', NEW.id)
                         ON CONFLICT (table_name, record_id) DO NOTHING;
                     END""")
        op.execute("""CREATE TRIGGER requests_insertion_order
                     AFTER INSERT ON requests
                     BEGIN
                         INSERT INTO record_insertions (table_name, record_id)
                         VALUES ('requests', NEW.id)
                         ON CONFLICT (table_name, record_id) DO NOTHING;
                     END""")


def _expand() -> None:
    # Alembic requires a unique target key for the composite tenant FK. This is
    # an index-only expand step and does not rewrite retained import batches.
    op.create_index("uq_import_batches_department_id_id", "import_batches", ["department_id", "id"], unique=True)
    _add_columns("requests", availability=False)
    _add_columns("availability", availability=True)
    op.create_index(
        "ix_requests_department_person_effective_until",
        "requests",
        ["department_id", "person_id", "effective_until"],
    )
    op.create_index(
        "ix_availability_department_person_effective_until",
        "availability",
        ["department_id", "person_id", "effective_until", "status"],
    )
    _restore_insertion_triggers()


def upgrade():
    if not _sqlite():
        _expand()
        return
    # Absences reference requests, so SQLite's table copy needs its foreign keys off, which only works outside a transaction.
    connection = op.get_bind()
    foreign_keys = connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one()
    with op.get_context().autocommit_block():
        connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
        try:
            connection.exec_driver_sql("SAVEPOINT request_leave_provenance")
            try:
                _expand()
                if connection.exec_driver_sql("PRAGMA foreign_key_check").first() is not None:
                    raise RuntimeError("Request and leave provenance migration failed its foreign-key check")
            except BaseException:
                connection.exec_driver_sql("ROLLBACK TO SAVEPOINT request_leave_provenance")
                raise
            finally:
                connection.exec_driver_sql("RELEASE SAVEPOINT request_leave_provenance")
        finally:
            connection.exec_driver_sql(f"PRAGMA foreign_keys={foreign_keys}")


def downgrade():
    raise RuntimeError("Forward-only: retain request and leave provenance")
