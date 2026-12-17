"""Expand published rotas with database ownership: inert organisation row policies.

Each table in the slice gets one permissive row policy, keyed to the transaction's organisation setting
(apps/api/db.py bind_organisation). Workspaces and publications compare their department's organisation; a new
publication must name a workspace of its own department, and a draft may replace only a visible publication. Shifts,
assignments and publication people are visible only through their visible parent, and new assignment and
publication-person rows must name people of the same organisation.

The policies change nothing until a later activation migration enables and forces row security on all five tables
together. Enabling it here would hide every row from the previous release, which binds no organisation. A
department-composite publication key also belongs to that reviewed step: it validates every stored row and
refuses a unit of work that inserts a publication before moving its workspace.
SQLite is the single-organisation local analogue, without row security.
"""
from alembic import op


revision = "0170_published_rota_ownership"
down_revision = "0169_definition_history_scope"
branch_labels = depends_on = None
SAFETY_CLASS = "additive"

# Read by the activation step and its tests; every policy's parent is in the same set.
TABLES = ("workspaces", "publications", "shifts", "assignments", "publication_people")


def upgrade():
    if op.get_bind().dialect.name == "postgresql":
        op.execute("""
            CREATE POLICY organisation_owner ON workspaces AS PERMISSIVE FOR ALL
            USING (EXISTS (SELECT 1 FROM departments d WHERE d.id = workspaces.department_id
                           AND d.organisation_id = current_setting('rota.organisation_id', true)))
            WITH CHECK (EXISTS (SELECT 1 FROM departments d WHERE d.id = workspaces.department_id
                                AND d.organisation_id = current_setting('rota.organisation_id', true))
                        AND (workspaces.replaces_publication_id IS NULL
                             OR EXISTS (SELECT 1 FROM publications p WHERE p.id = workspaces.replaces_publication_id)))
        """)
        op.execute("""
            CREATE POLICY organisation_owner ON publications AS PERMISSIVE FOR ALL
            USING (EXISTS (SELECT 1 FROM departments d WHERE d.id = publications.department_id
                           AND d.organisation_id = current_setting('rota.organisation_id', true)))
            WITH CHECK (EXISTS (SELECT 1 FROM departments d WHERE d.id = publications.department_id
                                AND d.organisation_id = current_setting('rota.organisation_id', true))
                        AND EXISTS (SELECT 1 FROM workspaces w WHERE w.id = publications.workspace_id
                                    AND w.department_id = publications.department_id))
        """)
        op.execute("""
            CREATE POLICY organisation_owner ON shifts AS PERMISSIVE FOR ALL
            USING (EXISTS (SELECT 1 FROM workspaces w WHERE w.id = shifts.workspace_id))
            WITH CHECK (EXISTS (SELECT 1 FROM workspaces w WHERE w.id = shifts.workspace_id))
        """)
        op.execute("""
            CREATE POLICY organisation_owner ON assignments AS PERMISSIVE FOR ALL
            USING (EXISTS (SELECT 1 FROM shifts s WHERE s.id = assignments.shift_id))
            WITH CHECK (EXISTS (SELECT 1 FROM shifts s WHERE s.id = assignments.shift_id)
                        AND EXISTS (SELECT 1 FROM people p WHERE p.id = assignments.person_id
                                    AND p.organisation_id = current_setting('rota.organisation_id', true))
                        AND (assignments.supervisor_person_id IS NULL
                             OR EXISTS (SELECT 1 FROM people p WHERE p.id = assignments.supervisor_person_id
                                        AND p.organisation_id = current_setting('rota.organisation_id', true))))
        """)
        op.execute("""
            CREATE POLICY organisation_owner ON publication_people AS PERMISSIVE FOR ALL
            USING (EXISTS (SELECT 1 FROM publications p WHERE p.id = publication_people.publication_id))
            WITH CHECK (EXISTS (SELECT 1 FROM publications p WHERE p.id = publication_people.publication_id)
                        AND EXISTS (SELECT 1 FROM people p WHERE p.id = publication_people.person_id
                                    AND p.organisation_id = current_setting('rota.organisation_id', true)))
        """)


def downgrade():
    raise RuntimeError("Forward-only migration: ownership policies are removed only by a reviewed forward repair")
