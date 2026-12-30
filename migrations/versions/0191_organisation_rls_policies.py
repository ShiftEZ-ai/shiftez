"""Prepare fail-closed tenant policies for the complete organisation ownership inventory.

This is the policy half of the forced-RLS rollout. Policies are installed while row security remains
disabled so the next migration can activate the complete set atomically. No rows, columns or
constraints are changed. Existing policies are retained because some also enforce parent-key
integrity, and the activation migration forces every organisation-owned table.
"""
import sqlalchemy as sa
from alembic import op


revision = '0191_organisation_rls_policies'
down_revision = '0190_org_policy_blueprints'
branch_labels = depends_on = None
SAFETY_CLASS = 'destructive'
DESTRUCTIVE_REVIEWED = (
    'Installs fail-closed PostgreSQL tenant policies for existing organisation-owned tables without changing rows, '
    'columns or constraints. Confirm after a verified backup and recover with a forward repair or restore.'
)

RESTRICTIVE_POLICIES = {
    'workspaces': "EXISTS (SELECT 1 FROM departments p WHERE p.id = workspaces.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'publications': "EXISTS (SELECT 1 FROM departments p WHERE p.id = publications.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'shifts': "EXISTS (SELECT 1 FROM workspaces p WHERE p.id = shifts.workspace_id AND EXISTS (SELECT 1 FROM departments d WHERE d.id = p.department_id AND d.organisation_id = current_setting('rota.organisation_id', true)))",
    'assignments': "EXISTS (SELECT 1 FROM shifts p WHERE p.id = assignments.shift_id AND EXISTS (SELECT 1 FROM workspaces w WHERE w.id = p.workspace_id AND EXISTS (SELECT 1 FROM departments d WHERE d.id = w.department_id AND d.organisation_id = current_setting('rota.organisation_id', true))))",
    'publication_people': "EXISTS (SELECT 1 FROM publications p WHERE p.id = publication_people.publication_id AND EXISTS (SELECT 1 FROM departments d WHERE d.id = p.department_id AND d.organisation_id = current_setting('rota.organisation_id', true)))",
    'shift_services': "EXISTS (SELECT 1 FROM shifts p WHERE p.id = shift_services.shift_id AND EXISTS (SELECT 1 FROM workspaces w WHERE w.id = p.workspace_id AND EXISTS (SELECT 1 FROM departments d WHERE d.id = w.department_id AND d.organisation_id = current_setting('rota.organisation_id', true))))",
}

# Password and institutional sign-in resolve the principal from platform-owned identity data before they know which
# organisation to bind. These policies expose only that principal's own role bindings and the parent rows needed to
# select a department. The normal organisation_owner policies remain in force, and no identity context is set after
# sign-in has bound its organisation.
# Sign-in starts before an organisation is known. These policies intentionally use only transaction-local settings
# populated from the candidate identity's own grants. A departments policy that queried role_bindings would recurse
# with role_bindings' normal parent-department policy under forced RLS.
SIGN_IN_POLICIES = {
    'departments': "id::text = ANY(string_to_array(current_setting('rota.sign_in_department_ids', true), ','))",
    'organisations': "id::text IN (SELECT d.organisation_id::text FROM departments d WHERE d.id::text = ANY(string_to_array(current_setting('rota.sign_in_department_ids', true), ',')))",
    'role_bindings': "identity_id = current_setting('rota.identity_id', true)",
}

POLICIES = {
    'absence_report_settings': "EXISTS (SELECT 1 FROM departments p WHERE p.id = absence_report_settings.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'account_links': "EXISTS (SELECT 1 FROM departments p WHERE p.id = account_links.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'agent_calls': "EXISTS (SELECT 1 FROM agent_grants p WHERE p.id = agent_calls.grant_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'agent_grants': "organisation_id = current_setting('rota.organisation_id', true)",
    'agent_tokens': "EXISTS (SELECT 1 FROM agent_grants p WHERE p.id = agent_tokens.grant_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'ai_calls': "EXISTS (SELECT 1 FROM departments p WHERE p.id = ai_calls.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'ai_provider_profiles': "EXISTS (SELECT 1 FROM departments p WHERE p.id = ai_provider_profiles.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'announcement_receipts': "((content_id IS NOT NULL AND EXISTS (SELECT 1 FROM department_content p WHERE p.id = announcement_receipts.content_id AND EXISTS (SELECT 1 FROM departments d WHERE d.id = p.department_id AND d.organisation_id = current_setting('rota.organisation_id', true)))) OR (event_occurrence_id IS NOT NULL AND EXISTS (SELECT 1 FROM event_occurrences p WHERE p.id = announcement_receipts.event_occurrence_id AND EXISTS (SELECT 1 FROM departments d WHERE d.id = p.department_id AND d.organisation_id = current_setting('rota.organisation_id', true)))))",
    'approvals': "EXISTS (SELECT 1 FROM workspaces p WHERE p.id = approvals.workspace_id AND EXISTS (SELECT 1 FROM departments d WHERE d.id = p.department_id AND d.organisation_id = current_setting('rota.organisation_id', true)))",
    'assignment_types': "EXISTS (SELECT 1 FROM departments p WHERE p.id = assignment_types.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'audit_events': "EXISTS (SELECT 1 FROM departments p WHERE p.id = audit_events.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'availability': "EXISTS (SELECT 1 FROM departments p WHERE p.id = availability.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'availability_patterns': "EXISTS (SELECT 1 FROM departments p WHERE p.id = availability_patterns.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'benchmark_results': "EXISTS (SELECT 1 FROM departments p WHERE p.id = benchmark_results.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'billing_details': "organisation_id = current_setting('rota.organisation_id', true)",
    'bulk_staged': "EXISTS (SELECT 1 FROM departments p WHERE p.id = bulk_staged.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'calendar_feeds': "EXISTS (SELECT 1 FROM departments p WHERE p.id = calendar_feeds.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'capabilities': "EXISTS (SELECT 1 FROM departments p WHERE p.id = capabilities.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'capability_grants': "EXISTS (SELECT 1 FROM departments p WHERE p.id = capability_grants.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'catalogue_conversions': "EXISTS (SELECT 1 FROM departments p WHERE p.id = catalogue_conversions.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'categories': "EXISTS (SELECT 1 FROM departments p WHERE p.id = categories.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'change_sets': "EXISTS (SELECT 1 FROM workspaces p WHERE p.id = change_sets.workspace_id AND EXISTS (SELECT 1 FROM departments d WHERE d.id = p.department_id AND d.organisation_id = current_setting('rota.organisation_id', true)))",
    'cohorts': "EXISTS (SELECT 1 FROM departments p WHERE p.id = cohorts.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'command_receipts': "EXISTS (SELECT 1 FROM departments p WHERE p.id = command_receipts.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'contact_types': "EXISTS (SELECT 1 FROM departments p WHERE p.id = contact_types.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'date_sets': "EXISTS (SELECT 1 FROM departments p WHERE p.id = date_sets.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'definition_history': "EXISTS (SELECT 1 FROM departments p WHERE p.id = definition_history.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'department_content': "EXISTS (SELECT 1 FROM departments p WHERE p.id = department_content.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'department_draft_settings': "EXISTS (SELECT 1 FROM departments p WHERE p.id = department_draft_settings.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'departments': "organisation_id = current_setting('rota.organisation_id', true)",
    'display_settings_versions': "EXISTS (SELECT 1 FROM departments p WHERE p.id = display_settings_versions.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'eligibilities': "EXISTS (SELECT 1 FROM departments p WHERE p.id = eligibilities.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'email_deliveries': "EXISTS (SELECT 1 FROM departments p WHERE p.id = email_deliveries.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'event_occurrences': "EXISTS (SELECT 1 FROM departments p WHERE p.id = event_occurrences.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'event_types': "EXISTS (SELECT 1 FROM departments p WHERE p.id = event_types.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'events': "EXISTS (SELECT 1 FROM departments p WHERE p.id = events.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'fairness_ledger': "EXISTS (SELECT 1 FROM departments p WHERE p.id = fairness_ledger.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'feedback_reports': "EXISTS (SELECT 1 FROM departments p WHERE p.id = feedback_reports.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'import_batches': "EXISTS (SELECT 1 FROM departments p WHERE p.id = import_batches.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'import_sources': "EXISTS (SELECT 1 FROM departments p WHERE p.id = import_sources.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'integration_credentials': "EXISTS (SELECT 1 FROM departments p WHERE p.id = integration_credentials.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'job_candidate_evidence': "EXISTS (SELECT 1 FROM jobs p WHERE p.id = job_candidate_evidence.job_id AND EXISTS (SELECT 1 FROM departments d WHERE d.id = p.department_id AND d.organisation_id = current_setting('rota.organisation_id', true)))",
    'job_feasibility_results': "EXISTS (SELECT 1 FROM jobs p WHERE p.id = job_feasibility_results.job_id AND EXISTS (SELECT 1 FROM departments d WHERE d.id = p.department_id AND d.organisation_id = current_setting('rota.organisation_id', true)))",
    'jobs': "EXISTS (SELECT 1 FROM departments p WHERE p.id = jobs.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'leave_balance_policies': "EXISTS (SELECT 1 FROM departments p WHERE p.id = leave_balance_policies.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'leave_types': "EXISTS (SELECT 1 FROM departments p WHERE p.id = leave_types.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'location_closures': "EXISTS (SELECT 1 FROM departments p WHERE p.id = location_closures.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'location_types': "EXISTS (SELECT 1 FROM departments p WHERE p.id = location_types.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'locations': "EXISTS (SELECT 1 FROM departments p WHERE p.id = locations.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'mailbox_connections': "EXISTS (SELECT 1 FROM departments p WHERE p.id = mailbox_connections.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'mailbox_oauth_flows': "EXISTS (SELECT 1 FROM departments p WHERE p.id = mailbox_oauth_flows.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'memberships': "EXISTS (SELECT 1 FROM departments p WHERE p.id = memberships.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'mentorships': "EXISTS (SELECT 1 FROM departments p WHERE p.id = mentorships.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'monitor_incidents': "EXISTS (SELECT 1 FROM departments p WHERE p.id = monitor_incidents.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'monitor_integrations': "EXISTS (SELECT 1 FROM departments p WHERE p.id = monitor_integrations.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'notification_policy_versions': "EXISTS (SELECT 1 FROM departments p WHERE p.id = notification_policy_versions.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'notification_preference_versions': "EXISTS (SELECT 1 FROM departments p WHERE p.id = notification_preference_versions.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'notifications': "EXISTS (SELECT 1 FROM outbox p WHERE p.id = notifications.outbox_id AND EXISTS (SELECT 1 FROM departments d WHERE d.id = p.department_id AND d.organisation_id = current_setting('rota.organisation_id', true)))",
    'operating_calendars': "EXISTS (SELECT 1 FROM departments p WHERE p.id = operating_calendars.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'organisations': "id = current_setting('rota.organisation_id', true)",
    'outbox': "EXISTS (SELECT 1 FROM departments p WHERE p.id = outbox.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'people': "organisation_id = current_setting('rota.organisation_id', true)",
    'person_contacts': "EXISTS (SELECT 1 FROM departments p WHERE p.id = person_contacts.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'planner_views': "EXISTS (SELECT 1 FROM departments p WHERE p.id = planner_views.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'planning_group_versions': "EXISTS (SELECT 1 FROM departments p WHERE p.id = planning_group_versions.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'planning_settings_versions': "EXISTS (SELECT 1 FROM departments p WHERE p.id = planning_settings_versions.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'policies': "EXISTS (SELECT 1 FROM departments p WHERE p.id = policies.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'policy_exceptions': "EXISTS (SELECT 1 FROM departments p WHERE p.id = policy_exceptions.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'policy_seed_lines': "EXISTS (SELECT 1 FROM departments p WHERE p.id = policy_seed_lines.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'programme_calendar_entries': "EXISTS (SELECT 1 FROM departments p WHERE p.id = programme_calendar_entries.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'programme_memberships': "EXISTS (SELECT 1 FROM departments p WHERE p.id = programme_memberships.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'programmes': "EXISTS (SELECT 1 FROM departments p WHERE p.id = programmes.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'publication_change_lists': "EXISTS (SELECT 1 FROM departments p WHERE p.id = publication_change_lists.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'push_attempts': "EXISTS (SELECT 1 FROM push_deliveries p WHERE p.id = push_attempts.delivery_id AND EXISTS (SELECT 1 FROM departments d WHERE d.id = p.department_id AND d.organisation_id = current_setting('rota.organisation_id', true)))",
    'push_deliveries': "EXISTS (SELECT 1 FROM departments p WHERE p.id = push_deliveries.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'push_enrollments': "EXISTS (SELECT 1 FROM departments p WHERE p.id = push_enrollments.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'push_installations': "EXISTS (SELECT 1 FROM departments p WHERE p.id = push_installations.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'push_subscription_versions': "EXISTS (SELECT 1 FROM push_installations p WHERE p.id = push_subscription_versions.installation_id AND EXISTS (SELECT 1 FROM departments d WHERE d.id = p.department_id AND d.organisation_id = current_setting('rota.organisation_id', true)))",
    'push_transport_leases': "EXISTS (SELECT 1 FROM outbox p WHERE p.id = push_transport_leases.outbox_id AND EXISTS (SELECT 1 FROM departments d WHERE d.id = p.department_id AND d.organisation_id = current_setting('rota.organisation_id', true)))",
    'recurring_series': "EXISTS (SELECT 1 FROM departments p WHERE p.id = recurring_series.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'reference_imports': "EXISTS (SELECT 1 FROM departments p WHERE p.id = reference_imports.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'requests': "EXISTS (SELECT 1 FROM departments p WHERE p.id = requests.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'resource_pools': "EXISTS (SELECT 1 FROM departments p WHERE p.id = resource_pools.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'review_decisions': "EXISTS (SELECT 1 FROM workspaces p WHERE p.id = review_decisions.workspace_id AND EXISTS (SELECT 1 FROM departments d WHERE d.id = p.department_id AND d.organisation_id = current_setting('rota.organisation_id', true)))",
    'review_delegations': "EXISTS (SELECT 1 FROM departments p WHERE p.id = review_delegations.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'review_routes': "EXISTS (SELECT 1 FROM departments p WHERE p.id = review_routes.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'role_bindings': "EXISTS (SELECT 1 FROM departments p WHERE p.id = role_bindings.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'rotation_attachments': "EXISTS (SELECT 1 FROM rotations p WHERE p.id = rotation_attachments.rotation_id AND EXISTS (SELECT 1 FROM departments d WHERE d.id = p.department_id AND d.organisation_id = current_setting('rota.organisation_id', true)))",
    'rotation_templates': "EXISTS (SELECT 1 FROM departments p WHERE p.id = rotation_templates.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'rotation_types': "EXISTS (SELECT 1 FROM departments p WHERE p.id = rotation_types.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'rotations': "EXISTS (SELECT 1 FROM departments p WHERE p.id = rotations.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'rule_acknowledgements': "EXISTS (SELECT 1 FROM departments p WHERE p.id = rule_acknowledgements.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'rule_source_bindings': "EXISTS (SELECT 1 FROM departments p WHERE p.id = rule_source_bindings.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'scheduling_facts': "EXISTS (SELECT 1 FROM departments p WHERE p.id = scheduling_facts.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'score_check_extraction_jobs': "EXISTS (SELECT 1 FROM departments p WHERE p.id = score_check_extraction_jobs.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'score_check_gap_decisions': "EXISTS (SELECT 1 FROM departments p WHERE p.id = score_check_gap_decisions.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'score_check_import_batches': "EXISTS (SELECT 1 FROM departments p WHERE p.id = score_check_import_batches.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'score_settings_versions': "EXISTS (SELECT 1 FROM departments p WHERE p.id = score_settings_versions.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'self_approval_permissions': "EXISTS (SELECT 1 FROM departments p WHERE p.id = self_approval_permissions.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'services': "EXISTS (SELECT 1 FROM departments p WHERE p.id = services.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'session_activity': "EXISTS (SELECT 1 FROM sessions p WHERE p.id = session_activity.session_id AND EXISTS (SELECT 1 FROM departments d WHERE d.id = p.department_id AND d.organisation_id = current_setting('rota.organisation_id', true)))",
    'sessions': "EXISTS (SELECT 1 FROM departments p WHERE p.id = sessions.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'shift_services': "EXISTS (SELECT 1 FROM shifts p WHERE p.id = shift_services.shift_id AND EXISTS (SELECT 1 FROM workspaces w WHERE w.id = p.workspace_id AND EXISTS (SELECT 1 FROM departments d WHERE d.id = w.department_id AND d.organisation_id = current_setting('rota.organisation_id', true))))",
    'source_mappings': "EXISTS (SELECT 1 FROM departments p WHERE p.id = source_mappings.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'staff_import_batches': "EXISTS (SELECT 1 FROM departments p WHERE p.id = staff_import_batches.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'staff_wishes': "EXISTS (SELECT 1 FROM departments p WHERE p.id = staff_wishes.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'swap_events': "EXISTS (SELECT 1 FROM swap_requests p WHERE p.id = swap_events.swap_id AND EXISTS (SELECT 1 FROM departments d WHERE d.id = p.department_id AND d.organisation_id = current_setting('rota.organisation_id', true)))",
    'swap_offer_audience': "EXISTS (SELECT 1 FROM swap_requests p WHERE p.id = swap_offer_audience.swap_id AND EXISTS (SELECT 1 FROM departments d WHERE d.id = p.department_id AND d.organisation_id = current_setting('rota.organisation_id', true)))",
    'swap_requests': "EXISTS (SELECT 1 FROM departments p WHERE p.id = swap_requests.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'table_view_defaults': "EXISTS (SELECT 1 FROM departments p WHERE p.id = table_view_defaults.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'table_views': "EXISTS (SELECT 1 FROM departments p WHERE p.id = table_views.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'tag_members': "EXISTS (SELECT 1 FROM departments p WHERE p.id = tag_members.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'tags': "EXISTS (SELECT 1 FROM departments p WHERE p.id = tags.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'trainee_notes': "EXISTS (SELECT 1 FROM departments p WHERE p.id = trainee_notes.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'type_lead_ownership': "EXISTS (SELECT 1 FROM departments p WHERE p.id = type_lead_ownership.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'wish_ledger': "EXISTS (SELECT 1 FROM departments p WHERE p.id = wish_ledger.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'wish_overrides': "EXISTS (SELECT 1 FROM departments p WHERE p.id = wish_overrides.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'workspace_access_versions': "EXISTS (SELECT 1 FROM workspaces p WHERE p.id = workspace_access_versions.workspace_id AND EXISTS (SELECT 1 FROM departments d WHERE d.id = p.department_id AND d.organisation_id = current_setting('rota.organisation_id', true)))",
    'workspace_baselines': "EXISTS (SELECT 1 FROM departments p WHERE p.id = workspace_baselines.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'workspace_config_keeps': "EXISTS (SELECT 1 FROM departments p WHERE p.id = workspace_config_keeps.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'workspace_fork_bases': "EXISTS (SELECT 1 FROM departments p WHERE p.id = workspace_fork_bases.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'workspace_merge_proposals': "EXISTS (SELECT 1 FROM departments p WHERE p.id = workspace_merge_proposals.department_id AND p.organisation_id = current_setting('rota.organisation_id', true))",
    'workspace_read_projections': "EXISTS (SELECT 1 FROM workspaces p WHERE p.id = workspace_read_projections.workspace_id AND EXISTS (SELECT 1 FROM departments d WHERE d.id = p.department_id AND d.organisation_id = current_setting('rota.organisation_id', true)))",
}


def upgrade():
    if op.get_bind().dialect.name != 'postgresql':
        return
    bind = op.get_bind()
    existing = {row[0] for row in bind.execute(sa.text(
        "SELECT tablename FROM pg_policies WHERE schemaname = current_schema() "
        "AND policyname = 'organisation_owner'"
    ))}
    for table, predicate in POLICIES.items():
        if table in existing:
            continue
        op.execute(
            f"CREATE POLICY organisation_owner ON {table} AS PERMISSIVE FOR ALL "
            f"USING ({predicate}) WITH CHECK ({predicate})"
        )
    # These tables already have permissive policies with additional parent-key integrity checks,
    # or may receive one from the parked published-rota activation migration.
    # A restrictive context policy adds the explicit transaction setting without widening those checks.
    for table, predicate in RESTRICTIVE_POLICIES.items():
        op.execute(
            f"CREATE POLICY organisation_context ON {table} AS RESTRICTIVE FOR ALL "
            f"USING ({predicate}) WITH CHECK ({predicate})"
        )
    # Sign-in starts before an organisation is known. These SELECT-only policies expose only the
    # candidate identity's own grants and their parent rows, so authentication can bind a tenant
    # without weakening the normal organisation_owner policies.
    existing_sign_in = {row[0] for row in bind.execute(sa.text(
        "SELECT tablename FROM pg_policies WHERE schemaname = current_schema() "
        "AND policyname = 'organisation_sign_in'"
    ))}
    for table, predicate in SIGN_IN_POLICIES.items():
        if table in existing_sign_in:
            continue
        op.execute(
            f"CREATE POLICY organisation_sign_in ON {table} AS PERMISSIVE FOR SELECT "
            f"USING ({predicate})"
        )


def downgrade():
    raise RuntimeError('Forward-only migration: retain organisation RLS policies')
