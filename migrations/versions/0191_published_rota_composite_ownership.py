"""Activate the published-rota ownership slice with composite tenant keys.

The previous revision installed inert policies so an older application could still run.  This
revision adds the organisation key to every row in that slice, fills it from the existing
parent chain, and then makes the key mandatory on PostgreSQL.  Foreign keys are added
``NOT VALID`` first so the DDL does not hold a validation lock while the constraint is
installed, then validated before row security is enabled.  SQLite keeps the single-tenant
analogue used by local tests and receives the same columns and backfill.
"""
from alembic import op
import sqlalchemy as sa


revision = "0191_rota_tenant_keys"
down_revision = "0190_org_policy_blueprints"
branch_labels = depends_on = None
SAFETY_CLASS = "destructive"
DESTRUCTIVE_REVIEWED = (
    "Activates forced row security and validates tenant composite foreign keys after a fill-only backfill; "
    "the change is expand-only and requires the verified pre-deploy backup required by the release gate."
)

TABLES = ("workspaces", "publications", "shifts", "assignments", "publication_people")


def _backfill():
    statements = (
        """UPDATE workspaces AS w SET organisation_id = (
               SELECT d.organisation_id FROM departments AS d WHERE d.id = w.department_id
           ) WHERE w.organisation_id IS NULL""",
        """UPDATE publications AS p SET organisation_id = (
               SELECT d.organisation_id FROM departments AS d WHERE d.id = p.department_id
           ) WHERE p.organisation_id IS NULL""",
        """UPDATE shifts AS s SET organisation_id = (
               SELECT w.organisation_id FROM workspaces AS w WHERE w.id = s.workspace_id
           ) WHERE s.organisation_id IS NULL""",
        """UPDATE assignments AS a SET organisation_id = (
               SELECT s.organisation_id FROM shifts AS s WHERE s.id = a.shift_id
           ) WHERE a.organisation_id IS NULL""",
        """UPDATE publication_people AS pp SET organisation_id = (
               SELECT p.organisation_id FROM publications AS p WHERE p.id = pp.publication_id
           ) WHERE pp.organisation_id IS NULL""",
    )
    for statement in statements:
        op.execute(statement)


def _postgres_constraints():
    # Every referenced pair has a unique key before the FK is installed.  The parent
    # department and people keys were added by 0165, while the slice parents are new here.
    constraints = (
        ("workspaces", "fk_workspaces_organisation_department", "organisation_id, department_id",
         "departments(organisation_id, id)"),
        ("publications", "fk_publications_organisation_department", "organisation_id, department_id",
         "departments(organisation_id, id)"),
        ("publications", "fk_publications_organisation_workspace", "organisation_id, workspace_id",
         "workspaces(organisation_id, id)"),
        ("workspaces", "fk_workspaces_organisation_context_draft", "organisation_id, context_draft_id",
         "workspaces(organisation_id, id)"),
        ("workspaces", "fk_workspaces_organisation_base_publication", "organisation_id, base_publication_id",
         "publications(organisation_id, id)"),
        ("workspaces", "fk_workspaces_organisation_replaces_publication", "organisation_id, replaces_publication_id",
         "publications(organisation_id, id)"),
        ("publications", "fk_publications_organisation_supersedes", "organisation_id, supersedes_id",
         "publications(organisation_id, id)"),
        ("shifts", "fk_shifts_organisation_workspace", "organisation_id, workspace_id",
         "workspaces(organisation_id, id)"),
        ("assignments", "fk_assignments_organisation_shift", "organisation_id, shift_id",
         "shifts(organisation_id, id) ON DELETE CASCADE"),
        ("assignments", "fk_assignments_organisation_person", "organisation_id, person_id",
         "people(organisation_id, id)"),
        ("assignments", "fk_assignments_organisation_supervisor", "organisation_id, supervisor_person_id",
         "people(organisation_id, id)"),
        ("publication_people", "fk_publication_people_organisation_publication", "organisation_id, publication_id",
         "publications(organisation_id, id)"),
        ("publication_people", "fk_publication_people_organisation_person", "organisation_id, person_id",
         "people(organisation_id, id)"),
    )
    for table, name, columns, parent in constraints:
        op.execute(
            f"ALTER TABLE {table} ADD CONSTRAINT {name} FOREIGN KEY ({columns}) REFERENCES {parent} NOT VALID"
        )
    for table, name, _, _ in constraints:
        op.execute(f"ALTER TABLE {table} VALIDATE CONSTRAINT {name}")


def _activate_postgres_rls():
    # Replace the inert parent-join policies with direct tenant-key policies.  The
    # composite FKs remain the integrity backstop when a caller supplies a parent id.
    for table in TABLES:
        op.execute(f"DROP POLICY organisation_owner ON {table}")
        if table == "publications":
            policy = """CREATE POLICY organisation_owner ON publications AS PERMISSIVE FOR ALL
                USING (organisation_id = current_setting('rota.organisation_id', true)
                       AND EXISTS (SELECT 1 FROM workspaces w
                                   WHERE w.id = publications.workspace_id
                                     AND w.organisation_id = current_setting('rota.organisation_id', true)
                                     AND w.department_id = publications.department_id))
                WITH CHECK (organisation_id = current_setting('rota.organisation_id', true)
                            AND EXISTS (SELECT 1 FROM workspaces w
                                        WHERE w.id = publications.workspace_id
                                          AND w.organisation_id = current_setting('rota.organisation_id', true)
                                          AND w.department_id = publications.department_id))"""
        else:
            policy = f"""CREATE POLICY organisation_owner ON {table} AS PERMISSIVE FOR ALL
                USING (organisation_id = current_setting('rota.organisation_id', true))
                WITH CHECK (organisation_id = current_setting('rota.organisation_id', true))"""
        op.execute(
            policy
        )
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")


def upgrade():
    bind = op.get_bind()
    postgres = bind.dialect.name == "postgresql"
    for table in TABLES:
        op.add_column(table, sa.Column("organisation_id", sa.String(36), nullable=True))
        if postgres:
            # A missing transaction context produces NULL and is rejected by NOT NULL.
            op.alter_column(
                table,
                "organisation_id",
                server_default=sa.text("current_setting('rota.organisation_id', true)"),
            )

    _backfill()

    if postgres:
        for table in ("workspaces", "publications", "shifts"):
            op.create_index(
                f"uq_{table}_organisation_id_id", table, ["organisation_id", "id"], unique=True
            )
        for table in TABLES:
            op.alter_column(table, "organisation_id", nullable=False)
        _postgres_constraints()
        _activate_postgres_rls()


def downgrade():
    raise RuntimeError("Forward-only migration: retain composite tenant ownership and forced row security")
