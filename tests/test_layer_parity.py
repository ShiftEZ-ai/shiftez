"""Regression checks for the standalone layer inventory and verifier."""
import ast
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys

import pytest

from ci import layer_parity
from ci.layer_parity import (
    BROWSER, HEAVY, INTEGRATION, PROTECTED_TEST_FILES, REQUIRED_PROOF, UNIT,
    build_shadow_plan, classify_test_file_ast, is_protected, protected_body_nodes, verify_layer_parity,
)


ROOT = Path(__file__).resolve().parents[1]
FILE = "tests/test_example.py"
A = FILE + "::test_value[one]"
B = FILE + "::test_value[two]"
C = FILE + "::TestCases::test_golden_scenarios"
D = "tests/test_browser_example.py::test_page"
E = "tests/test_cost.py::test_budget"
F = "tests/test_leavers.py::test_example"
IDS = [A, B, C, D, E, F]
PLAN = {FILE: INTEGRATION, A: UNIT, C: UNIT, D: BROWSER, E: HEAVY, F: REQUIRED_PROOF}
OBSERVED = {UNIT: [C, A], INTEGRATION: [B], BROWSER: [D], HEAVY: [E], REQUIRED_PROOF: [F]}


def test_mixed_file_uses_exact_overrides_and_keeps_each_occurrence_without_mutation():
    observed = {**OBSERVED, INTEGRATION: [B, B]}
    inputs = (IDS + [B], PLAN, observed)
    original = deepcopy(inputs)
    result = verify_layer_parity(inputs[0], PLAN, observed=observed)
    assert result == {**observed, UNIT: sorted([A, C])}
    assert inputs == original
    assert verify_layer_parity(list(reversed(inputs[0])), PLAN) == result


@pytest.mark.parametrize("change,reason", [
    ({D: None}, "unassigned"),
    ({"tests/test_lost.py": UNIT}, "orphan"),
    ({FILE + "::test_lost": UNIT}, "orphan"),
    ({B: UNIT}, "zero"),
    ({A: "typo"}, "invalid"),
    ({A: [UNIT, INTEGRATION]}, "invalid"),
    ({C: None}, "protected"),
])
def test_rejects_invalid_assignments(change, reason):
    plan = {node: value for node, value in (PLAN | change).items() if value is not None}
    with pytest.raises(ValueError, match=reason):
        verify_layer_parity(IDS, plan)


@pytest.mark.parametrize("change", [
    {UNIT: [A, A]},  # equal totals, different identities
    {UNIT: [C, B], INTEGRATION: [A]},  # exact global multiset, wrong legs
    {UNIT: [A]}, {UNIT: []}, {INTEGRATION: [A, B]},
    {BROWSER: [D, D]}, {HEAVY: [E, FILE + "::test_phantom"]},
    {"other": []}, {HEAVY: E}, {UNIT: {A: 1, C: 1}},
])
def test_rejects_missing_extra_duplicate_cross_layer_or_filtered_observations(change):
    with pytest.raises(ValueError):
        verify_layer_parity(IDS, PLAN, observed=OBSERVED | change)


def test_missing_leg_and_collapsed_collection_are_not_evidence():
    with pytest.raises(ValueError, match="observed layers"):
        verify_layer_parity(IDS, PLAN, observed={UNIT: IDS})
    with pytest.raises(ValueError, match="mismatch"):
        verify_layer_parity(IDS + [B], PLAN, observed=OBSERVED)
    with pytest.raises(ValueError, match="mismatch"):
        verify_layer_parity([A, A, B], {FILE: UNIT}, observed={UNIT: [A, B, B]}, enabled_layers=[UNIT])


@pytest.mark.parametrize("nodes", [[], [None], ["tests/../test_x.py::test_y"], [FILE], [A[:-1]], set(IDS)])
def test_collection_requires_valid_ids_and_multiplicity(nodes):
    with pytest.raises(ValueError):
        verify_layer_parity(nodes, PLAN)


def test_enabled_layers_are_explicit_and_cannot_hide_empty_or_unknown_buckets():
    assert verify_layer_parity([A], {A: UNIT}, enabled_layers=[UNIT]) == {UNIT: [A]}
    for layers in ([], ["typo"], [UNIT, UNIT], [INTEGRATION], [UNIT, HEAVY]):
        with pytest.raises(ValueError):
            verify_layer_parity([A], {A: UNIT}, enabled_layers=layers)


@pytest.mark.parametrize("suite", [
    "mandatory_safety_rules", "mandatory_duty_runs", "golden_scenarios", "cp_sat_generation",
    "organisation_isolation", "tenant_boundary", "data_safety", "migration_ids", "alembic",
    "privacy_check", "public_denylist", "pii", "auth", "permissions", "self_approval",
    "review_verdict", "working_policy", "merge_gates", "quarantine_validity", "node_census",
    "layer_parity", "security", "cross_org", "concurrent_writes", "known_failures",
    "policy_importer_v32", "postgres_markers", "stop_loss", "timing_guard",
])
def test_protection_beats_every_file_default_and_exact_downgrade(suite):
    file = f"tests/test_{suite}.py"
    node = file + "::test_example[one]"
    for layer in (INTEGRATION, BROWSER, HEAVY):
        for plan in ({file: layer}, {file: UNIT, node: layer}):
            with pytest.raises(ValueError, match="protected"):
                verify_layer_parity([node], plan, enabled_layers=[UNIT, layer])


def test_protection_checks_directory_class_and_function_before_parameters():
    for node in ("tests/privacy/test_example.py::test_x", FILE + "::TestPermissions::test_x",
                 FILE + "::test_migration[normal]"):
        with pytest.raises(ValueError, match="protected"):
            verify_layer_parity([node], {node: INTEGRATION}, enabled_layers=[INTEGRATION])


def test_reviewed_files_cover_hard_limits_and_critical_test_paths():
    limits = (ROOT / "AGENTS.md").read_text(encoding="utf-8").split("## Hard limits")[1].split("## ")[0]
    review = (ROOT / "ci/review_required_paths.txt").read_text(encoding="utf-8")
    required = set(re.findall(r"tests/test_\w+\.py", limits + review))
    assert required and required <= PROTECTED_TEST_FILES
    assert "tests/test_public_denylist.py" in PROTECTED_TEST_FILES


@pytest.mark.parametrize("suite", [
    "auditor_write_guards", "duty_rank_visibility", "contact_configuration", "leavers",
    "directory_endpoint", "self_profile", "identity_person_link", "account_onboarding", "person_history",
    "browser_person_card", "browser_session", "identity_store", "data_crypto", "person_record",
    "bulk_staged", "generation_sequence", "view_defaults_print_api", "requests_decided_filter",
    "read_io", "bulk_action_subject_binding", "live_scopes",
    "backup_job", "publish_test_people_guard", "publish_test_people_guard_r3",
    "publish_test_people_guard_r4", "deployment_preflight",
])
def test_reviewed_suites_cannot_move_to_later_tiers(suite):
    file = f"tests/test_{suite}.py"
    node = file + "::test_example"
    for layer in (INTEGRATION, BROWSER, HEAVY):
        for plan in ({file: layer}, {file: REQUIRED_PROOF, node: layer}):
            with pytest.raises(ValueError, match="protected"):
                verify_layer_parity([node], plan, enabled_layers=[layer, REQUIRED_PROOF])


@pytest.mark.parametrize("node", [
    "tests/test_identity_person_link.py::test_a_person_of_another_organisation_is_refused",
    "tests/test_bulk_reference_batch.py::test_people_creation_undo_refuses_another_organisation",
    "tests/test_publication_check_currency.py::test_another_organisations_stored_quotas_do_not_reach_a_publication",
    "tests/test_email_delivery.py::test_legacy_smtp_event_cannot_borrow_another_organisers_connected_microsoft_mailbox",
    "tests/test_generation_population.py::test_apply_rejects_untrusted_scoped_proposal_before_any_assignment_writes",
    "tests/test_score_check.py::test_untrusted_extraction_never_applies_foreign_ids_or_invented_references",
    "tests/test_score_check_ai.py::test_untrusted_extraction_references_are_rejected_before_persistence",
    "tests/test_scoring_c2_seed_version.py::test_seeders_do_not_trust_an_enabled_maintenance_identity",
    "tests/test_browser_operator_governance_actions.py::"
    "test_exact_step_delegated_review_then_ui_revoke_blocks_publication_without_changing_snapshot",
    "tests/test_browser_session_shell.py::test_sign_out_navigates_to_provider_logout_after_revoking_app_session",
])
def test_boundary_and_session_cases_require_pr_proof(node):
    assert is_protected(node)
    for layer in (INTEGRATION, BROWSER, HEAVY):
        with pytest.raises(ValueError, match="protected"):
            verify_layer_parity([node], {node: layer}, enabled_layers=[layer])


@pytest.mark.parametrize("node,by_name,by_body", [
    ("tests/test_be5_rota_adjustments.py::"
     "test_companion_cover_refuses_a_person_adjustment_but_applies_it_to_everyone", False, True),
    ("tests/test_be5_rota_adjustments.py::test_spread_adjustment_refuses_a_person_but_allows_the_whole_line",
     False, True),
    ("tests/test_score_check_parser.py::test_archive_relationship_traversal_and_shared_string_index_are_rejected",
     True, True),
    ("tests/test_worker_write_timeouts.py::test_cgroup_path_never_escapes_the_cgroup_root", True, True),
    ("tests/test_agent_context_budget.py::test_check_rejects_working_tree_symlink_replacement", True, False),
    ("tests/test_department_quota_calendar.py::"
     "test_changed_calendar_selection_requires_an_active_same_department_calendar", True, True),
    ("tests/test_operations_history_query.py::"
     "test_operations_search_states_and_kinds_cover_all_history_without_changing_metrics", False, True),
])
def test_repo_safety_path_and_tenant_cases_require_pr_proof(node, by_name, by_body):
    file, name = node.split("::")
    assert name in classify_test_file_ast(ROOT / file)
    if by_name:
        assert is_protected(node)
    if by_body:
        assert node in protected_body_nodes(ROOT, [file])
    assert is_protected(node, repo_root=ROOT)
    with pytest.raises(ValueError, match="protected"):
        verify_layer_parity([node], {node: INTEGRATION}, enabled_layers=[INTEGRATION], repo_root=ROOT)


def test_repo_boundary_cases_require_pr_proof():
    examples = {
        "tests/test_rota_summary.py::test_summary_cannot_read_a_foreign_department_workspace",
        "tests/test_schedule_export.py::test_other_department_and_organisation_cannot_download_either_source",
        "tests/test_self_profile.py::test_foreign_organisation_person_binding_is_not_read",
        "tests/test_directory_endpoint.py::test_anonymous_cannot_read_the_directory",
        "tests/test_department_settings.py::test_department_admin_cannot_change_another_departments_organisation_settings",
        "tests/test_identity_person_link.py::test_only_admins_change_a_link_and_never_their_own",
        "tests/test_person_history.py::test_foreign_or_unknown_subject_is_not_read",
        "tests/test_feedback_api.py::test_foreign_reports_are_readable_only_by_developer_and_auditor",
        "tests/test_account_onboarding.py::test_batch_refuses_other_department_and_non_admin",
        "tests/test_fairness_goals_single_flight.py::test_other_departments_and_organisations_never_reach_the_shared_body",
        "tests/test_browser_bulk.py::test_admin_removes_a_leavers_personal_details",
        "tests/test_bulk_staged.py::test_staged_changes_are_owner_only_and_reopen_rechecks_without_saving",
        "tests/test_bulk_staged.py::test_drop_requires_owner_and_current_revision_and_preserves_history",
        "tests/test_generation_sequence.py::test_sequence_event_subscription_checks_owner_and_every_workspace",
        "tests/test_view_defaults_print_api.py::test_privatizing_default_view_cannot_expose_it_to_other_people",
        "tests/test_requests_decided_filter.py::test_decided_filter_keeps_existing_department_and_person_scope",
        "tests/test_read_io.py::test_static_paths_cannot_escape_the_served_directory",
        "tests/test_bulk_action_subject_binding.py::test_action_owner_and_target_aliases_cannot_redirect_a_selected_record",
        "tests/test_live_scopes.py::test_sse_exposes_a_command_key_only_to_its_writer",
        "tests/test_browser_rule_lines_db.py::test_history_names_a_scope_change_when_person_labels_are_withheld",
        "tests/test_browser_rota_archive.py::test_direct_link_to_archived_draft_hides_restore_for_read_only_reader",
        "tests/test_collection_condition_domain.py::test_table_metadata_cannot_make_a_viewer_token_valid_for_rules",
        "tests/test_generation_queue_preparation.py::test_generation_scope_fields_refuse_outside_and_accept_owned_population",
        "tests/test_autoscheduler_audit_precedence.py::test_optional_or_negated_person_cannot_override_group_cap",
        "tests/test_fractional_quota_targets.py::test_fractional_targets_do_not_relax_count_bounds",
        "tests/test_autoscheduler_audit_scoping.py::test_midnight_specific_line_does_not_relax_general_before_it_holds",
        "tests/test_publication_type_baseline.py::test_effective_issued_definition_keeps_the_strictest_trainee_cap",
        "tests/test_rule_proof_shortages_rc12.py::test_exact_objective_capture_keeps_staffing_shortages_hard",
    }
    boundary = re.compile(
        r"_(?:foreign|(?:an)?other_departments?|cannot_(?:read|download)|non_admins?|"
        r"admins?_only|only_admins?|staff_cannot|anonymous|leavers?)(?:_|$)"
    )
    # Derive the expected IDs independently of the production detector.
    signals = {401, 403, "401", "403", "Forbidden", "FORBIDDEN", "PermissionError", "ALWAYS_MANDATORY_KINDS"}
    nodes = set()
    bodies = set()

    def collect(statements, prefix, check_body):
        for fn in statements:
            if isinstance(fn, ast.ClassDef):
                collect(fn.body, prefix + fn.name + "::", check_body)
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) or not fn.name.startswith("test_"):
                continue
            node = prefix + fn.name
            if node in examples or boundary.search(fn.name):
                nodes.add(node)
            if not check_body:
                continue
            for part in ast.walk(fn):
                if (isinstance(part, ast.Constant) and part.value in signals
                        or isinstance(part, ast.Name) and part.id in signals
                        or isinstance(part, ast.Attribute) and part.attr in signals):
                    bodies.add(node)
                    break

    example_files = {node.partition("::")[0] for node in examples}
    signal = re.compile(rb"\b(?:401|403|Forbidden|FORBIDDEN|PermissionError|ALWAYS_MANDATORY_KINDS)\b")
    for path in (ROOT / "tests").rglob("test_*.py"):
        file = path.relative_to(ROOT).as_posix()
        source = path.read_bytes()
        check_body = signal.search(source)
        names = re.findall(rb"def\s+(test_\w+)", source)
        if check_body or file in example_files or any(boundary.search(name.decode()) for name in names):
            collect(ast.parse(source, filename=file).body, file + "::", check_body)
    assert examples <= nodes
    assert not {node for node in nodes if not is_protected(node)}
    assert bodies and bodies <= protected_body_nodes(ROOT)
    example = min(bodies)
    with pytest.raises(ValueError, match="protected"):
        verify_layer_parity([example], {example: UNIT}, enabled_layers=[UNIT])
    nodes.update(bodies)
    report = build_shadow_plan(sorted(nodes), markers={node: ["integration"] for node in nodes},
                               repo_root=ROOT, enabled_layers=[REQUIRED_PROOF])
    assert report["assignments"] == dict.fromkeys(nodes, REQUIRED_PROOF)


@pytest.mark.parametrize("word", [
    "aggregate", "delegated", "accessible_name", "accessibility", "a11y", "authoring", "authored", "maintenance",
])
def test_unrelated_words_do_not_force_required_proof(word):
    node = f"tests/test_{word}.py::test_{word}[access_gate]"
    # Delegated review is protected in its own right, independently of "gate".
    expected = REQUIRED_PROOF if word == "delegated" else INTEGRATION
    assert is_protected(node) == (expected == REQUIRED_PROOF)
    report = build_shadow_plan([node], markers={node: ["integration"]}, enabled_layers=[expected])
    assert report["assignments"] == {node: expected}


@pytest.mark.parametrize("name", [
    "test_access", "test_gate", "test_gates_open", "TestGate::test_x",
    "test_forbid_inaccessible_people", "test_author_is_excluded", "test_signing_in",
    "test_cross_department", "test_wrong_department", "test_department_scoped", "test_isolated_organisations",
    "test_cannot_download", "test_non_admin", "test_admin_only", "test_only_admins", "test_staff_cannot",
    "test_anonymous", "test_signed_out", "test_anonymising", "test_leavers", "test_contact", "test_personal_details",
    "test_min_rest", "test_restriction", "test_supervision_limit", "test_maximum_participants", "test_team_lead",
    "test_delegation", "test_revoke", "test_revoked", "test_revokes", "test_revoking", "test_revocation",
    "test_signout", "test_sign_out", "test_logout", "test_trusts", "test_another_organization",
    "test_owner_only", "test_requires_owner", "test_checks_owner", "test_privatizing", "test_withheld",
    "test_read_only_reader", "test_read_only_viewers", "test_escape", "test_redirect", "test_not_relax",
    "test_never_relaxes", "test_without_weakening", "test_strictest", "test_cannot_override",
    "test_keeps_limits_hard", "test_viewer_token", "test_refuse_outside", "test_only_to_its_writer",
    "test_escapes", "test_escaped", "test_escaping", "test_redirects", "test_redirected", "test_redirecting",
    "test_withhold", "test_withholds", "test_withholding", "test_viewer_tokens", "test_cannot_be_relaxed",
    "test_never_relaxing", "test_refuses_outside", "test_refused_outside", "test_refusing_outside",
    "test_traversal", "test_traverse", "test_traverses", "test_traversed", "test_traversing",
    "test_symlink", "test_symlinks", "test_same_department", "test_same_dept", "test_same_org",
    "test_same_organisation",
])
def test_whole_protected_words_still_match(name):
    assert is_protected(FILE + "::" + name)


@pytest.mark.parametrize("expression", [
    "'SAFETY_RULE'", "errors.SAFETY_LIMIT", "SAFETY_CAP", "'SAFETY_REST'", "'../../outside.xml'",
    "'foreign secret'", "foreign", "outsider", "'an outsider'", "lookup(foreign=True)", "record.foreign_id",
    "second_dept", "second_org", "other_dept", "other_org", "m.Department(), Department()",
    "Organisation(), m.Organisation()",
])
def test_opaque_safety_path_and_tenant_signals_require_body_proof(tmp_path, expression):
    path = tmp_path / FILE
    path.parent.mkdir()
    path.write_text(f"def test_value(): return {expression}\n", encoding="utf-8")
    assert protected_body_nodes(tmp_path) == {FILE + "::test_value"}


def test_single_tenant_and_unrelated_substrings_do_not_require_body_proof(tmp_path):
    path = tmp_path / FILE
    path.parent.mkdir()
    path.write_text("""
def test_value():
    return Department(), m.Organisation(), foreigner, outsiders, 'nonforeign'
""", encoding="utf-8")
    assert not is_protected(A, repo_root=tmp_path)


def test_body_cache_uses_digests_and_detects_same_length_edits(tmp_path):
    path = tmp_path / FILE
    path.parent.mkdir()
    for code, protected in [(403, True), (404, False)]:
        source = f"def test_value(): assert status == {code}\n".encode()
        path.write_bytes(source)
        assert is_protected(A, repo_root=tmp_path) is protected
        assert (FILE, hashlib.sha256(source).digest()) in layer_parity._BODY_CACHE


def test_opaque_body_proof_survives_parameters_layer_overrides_and_skips(tmp_path):
    path = tmp_path / FILE
    path.parent.mkdir()
    path.write_text("""
raise AssertionError("must never execute")
class TestCases:
    async def test_value(self, h):
        h.get(status=403)
    def test_label(self):
        # Forbidden, 401, other_org
        assert "accessible_name"
def test_first():
    assert response.status_code == 401
def test_second():
    assert error.code == "FORBIDDEN"
def test_third():
    with pytest.raises(PermissionError): run()
def test_fourth():
    assert kinds <= rules.ALWAYS_MANDATORY_KINDS
def test_fifth():
    assert response.status == HTTPStatus.FORBIDDEN
def test_sixth():
    with pytest.raises(Forbidden): run()
def test_seventh():
    h.get(foreign_id, status=404)
def test_eighth():
    assert other_org not in rows
def test_ninth():
    assert not visible(other_dept)
def test_tenth():
    assert missing.status == 404
@pytest.mark.parametrize("code", [200, 403])
def test_eleventh(code):
    assert result.status == code
""", encoding="utf-8")
    names = ("TestCases::test_value", "test_first", "test_second", "test_third", "test_fourth",
             "test_fifth", "test_sixth", "test_seventh", "test_eighth", "test_ninth", "test_eleventh")
    expected = {FILE + "::" + name for name in names}
    assert protected_body_nodes(tmp_path) == expected
    node = FILE + "::TestCases::test_value[one]"
    assert not is_protected(node)
    assert is_protected(node, repo_root=tmp_path)
    for layer in (UNIT, INTEGRATION, BROWSER, HEAVY):
        with pytest.raises(ValueError, match="protected"):
            verify_layer_parity([node], {FILE: REQUIRED_PROOF, node: layer},
                                enabled_layers=[REQUIRED_PROOF, layer], repo_root=tmp_path)
    with pytest.raises(ValueError, match="cannot be skipped"):
        verify_layer_parity([node], {FILE: REQUIRED_PROOF}, observed={REQUIRED_PROOF: []},
                            enabled_layers=[REQUIRED_PROOF], allowed_skips=[node], repo_root=tmp_path)
    for options in ({"root": tmp_path}, {"markers": {node: ["unit"]}, "repo_root": tmp_path}):
        report = build_shadow_plan([node], enabled_layers=[REQUIRED_PROOF], **options)
        assert report["assignments"] == {node: REQUIRED_PROOF}
    path.write_text("def test_value(): pass", encoding="utf-8")
    assert not protected_body_nodes(tmp_path)


def test_extra_protection_applies_to_every_case_without_replacing_reviewed_files():
    markers = {A: ["unit"], B: ["integration"], F: ["browser"]}
    report = build_shadow_plan([A, B, F], markers=markers, enabled_layers=[UNIT, REQUIRED_PROOF],
                               extra_protected_files={FILE})
    assert report["assignments"] == {A: UNIT, B: REQUIRED_PROOF, F: REQUIRED_PROOF}
    with pytest.raises(ValueError, match="protected"):
        verify_layer_parity(IDS, PLAN, extra_protected_files=[FILE])


@pytest.mark.parametrize("extra", [FILE, [A], ["tests/test_unknown.py"], [FILE, FILE], [None], {}])
def test_invalid_extra_protection_fails_closed(extra):
    with pytest.raises(ValueError, match="protected file"):
        verify_layer_parity(IDS, PLAN, extra_protected_files=extra)


def test_reviewed_skip_only_accounts_for_one_matching_occurrence():
    observed = OBSERVED | {UNIT: [C]}
    assert verify_layer_parity(IDS, PLAN, observed=observed, allowed_skips={A})[UNIT] == sorted([A, C])
    for nodes, skips in ((IDS, ()), (IDS, [B]), (IDS + [A], [A])):
        with pytest.raises(ValueError, match="mismatch"):
            verify_layer_parity(nodes, PLAN, observed=observed, allowed_skips=skips)
    with pytest.raises(ValueError, match="mismatch"):
        verify_layer_parity(IDS, PLAN, observed=observed | {HEAVY: [A, E]}, allowed_skips=[A])


@pytest.mark.parametrize("skips", [A, [FILE], [A, A], [None], {A: True}])
def test_invalid_skip_entries_are_refused(skips):
    with pytest.raises(ValueError, match="skip"):
        verify_layer_parity(IDS, PLAN, observed=OBSERVED, allowed_skips=skips)


@pytest.mark.parametrize("node,layer", [(C, UNIT), (F, REQUIRED_PROOF)])
def test_reviewed_skip_cannot_excuse_missing_protected_proof(node, layer):
    observed = OBSERVED | {layer: [item for item in OBSERVED[layer] if item != node]}
    with pytest.raises(ValueError, match="protected ID cannot be skipped"):
        verify_layer_parity(IDS, PLAN, observed=observed, allowed_skips=[node])


def test_shadow_requires_collected_markers_or_explicit_offline_diagnostics():
    with pytest.raises(ValueError, match="collected markers"):
        build_shadow_plan([A], enabled_layers=[UNIT])


def test_collected_markers_split_parameters_and_pin_even_browser_and_heavy_cases():
    markers = {A: ["unit"], B: ["integration", "postgresql"], C: ["browser"],
               D: ["browser", "postgres"], E: ["integration"], F: ["unit"]}
    report = build_shadow_plan(IDS, markers=markers)
    assert report["assignments"] == {A: UNIT, B: HEAVY, C: REQUIRED_PROOF, D: BROWSER,
                                     E: INTEGRATION, F: UNIT}
    assert report["summary"]["pinned_from"] == {BROWSER: 1, UNIT: 1}
    assert report["summary"]["protected_total"] == 2
    assert report["summary"]["protected_already_unit"] == 1
    assert report["summary"]["protected_promoted_to_required_pr"] == 1
    marks = markers | {C: ["integration", "cpu_budget"]}
    heavy = build_shadow_plan(IDS, markers=marks)
    assert heavy["summary"]["pinned_from"] == {HEAVY: 1, UNIT: 1}
    assert heavy["assignments"][C] == REQUIRED_PROOF
    assert json.loads(json.dumps(report)) == build_shadow_plan(IDS[::-1], markers=markers)


@pytest.mark.parametrize("markers", [{}, {A: ["unit"], B: ["unit"]}, {A: ["browser", "unit"]},
                                      {A: ["typo"]}, {A: "unit"}])
def test_rejects_partial_or_conflicting_marker_evidence(markers):
    with pytest.raises(ValueError):
        build_shadow_plan([A], markers=markers, enabled_layers=[UNIT])


def test_ast_follows_local_helpers_fixtures_and_inherited_marks_without_executing(tmp_path):
    path = tmp_path / "test_example.py"
    path.write_text("""
raise AssertionError("must never execute")
def via_client():
    return TestClient(FastAPI())
def test_client():
    via_client()
def test_sql(db):
    pass
def test_uses_pg(pg):
    pass
@pytest.mark.usefixtures("h")
def test_indirect():
    pass
def test_attr(model):
    return model.page
async def test_engine():
    sqlite3.connect()
def test_label():
    return "sqlite3 TestClient"
@pytest.mark.wall_benchmark
def test_wall():
    pass
class Cases:
    pytestmark = [pytest.mark.postgres]
    def test_backend(self):
        pass
@pytest.mark.browser
class TestViews:
    def test_ui(self, h):
        pass
""", encoding="utf-8")
    assert classify_test_file_ast(path) == {
        "test_client": INTEGRATION, "test_sql": INTEGRATION, "test_engine": INTEGRATION,
        "test_uses_pg": HEAVY, "test_indirect": INTEGRATION, "test_attr": UNIT,
        "test_label": UNIT, "test_wall": HEAVY, "Cases::test_backend": HEAVY,
        "TestViews::test_ui": BROWSER,
    }


def test_ast_refuses_unresolved_declarations_and_invalid_source(tmp_path):
    path = tmp_path / FILE
    path.parent.mkdir()
    path.write_text("def test_other(): pass", encoding="utf-8")
    with pytest.raises(ValueError, match="missing test declaration"):
        build_shadow_plan([A], root=tmp_path, enabled_layers=[UNIT])
    path.write_text("def broken(", encoding="utf-8")
    with pytest.raises(SyntaxError):
        classify_test_file_ast(path)


def test_repo_shadow_plan_covers_unit_integration_mixed_browser_heavy_and_protected():
    cases = {
        "autoschedule_stop_conditions": {"test_clock_stop_uses_department_timezone_and_supports_midnight": UNIT},
        "api_startup": {"test_readiness_waits_for_warmup": INTEGRATION},
        "about": {"test_about_without_a_build_and_signed_out": INTEGRATION},
        "affected_failures": {"test_selection_without_failure_reports_is_unchanged": UNIT,
                              "test_failed_node_from_a_report_joins_the_selection": INTEGRATION},
        "browser_about": {"test_about_shows_one_release_with_its_facts_and_copies_them": BROWSER},
        "audit_resource_scale": {"test_sparse_resource_cpu_budget": HEAVY},
        "solver_supervision_scale": {"test_department_supervised_candidate_trials_cpu_budget": HEAVY},
        "mandatory_duty_runs": {"test_rest_rule_loads_published_context_beyond_the_default_snapshot_window": INTEGRATION},
    }
    expected = {}
    for suite, tests in cases.items():
        path = f"tests/test_{suite}.py"
        assert tests.items() <= classify_test_file_ast(ROOT / path).items()
        for name, layer in tests.items():
            protected = suite in {"about", "mandatory_duty_runs", "solver_supervision_scale"}
            expected[f"{path}::{name}"] = REQUIRED_PROOF if protected else layer
    nodes = list(expected)
    report = build_shadow_plan(nodes, root=ROOT)
    assert report["assignments"] == expected
    assert report["summary"] == {
        "parity": "PASS", "collected": 9, "files": 8, "unit_only": 1, "integration_only": 3,
        "mixed": 1, "browser": 1, "budget_only": 2, "protected_total": 3,
        "protected_already_unit": 0, "protected_promoted_to_required_pr": 3,
        "pinned_from": {INTEGRATION: 2, HEAVY: 1},
        "layers": {UNIT: 2, REQUIRED_PROOF: 3, INTEGRATION: 2, BROWSER: 1, HEAVY: 1},
    }
    buckets = verify_layer_parity(nodes, expected)
    assert sorted(node for ids in buckets.values() for node in ids) == sorted(nodes)


def test_isolated_cli_rejects_duplicate_keys_missing_and_filtered_observations(tmp_path):
    def write(name, data):
        path = tmp_path / name
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def run(*args):
        return subprocess.run([sys.executable, "-I", ROOT / "ci/layer_parity.py", collection, *args],
                              cwd=tmp_path, capture_output=True, text=True, timeout=10)

    (tmp_path / "tests").mkdir()
    for file in {node.partition("::")[0] for node in IDS}:
        (tmp_path / file).write_text("def test_value(): pass", encoding="utf-8")
    collection = write("nodes", IDS)
    plan = write("plan", PLAN)
    result = run("verify", plan, write("observed", OBSERVED))
    assert result.returncode == 0 and json.loads(result.stdout)["parity"] == "PASS"
    for observed in (None, OBSERVED | {HEAVY: []}):
        result = run("verify", plan, write("observed", observed))
        assert result.returncode == 1 and json.loads(result.stdout)["parity"] == "FAIL"
    plan.write_text('{"a":"x","a":"y"}', encoding="utf-8")
    result = run("verify", plan, write("observed", OBSERVED))
    assert result.returncode == 1 and "duplicate JSON key" in result.stdout
    markers = {A: ["unit"], B: ["integration"], C: ["unit"], D: ["browser"],
               E: ["unit", "cpu_budget"], F: ["integration"]}
    result = run("shadow", "--markers", write("markers", markers))
    assert result.returncode == 0 and json.loads(result.stdout)["summary"]["parity"] == "PASS"
    (tmp_path / FILE).write_text("def test_value(): assert code == 403", encoding="utf-8")
    result = run("verify", write("plan", PLAN), write("observed", OBSERVED))
    assert result.returncode == 1 and "protected ID" in result.stdout
    (tmp_path / FILE).unlink()
    assert run("shadow", "--markers", write("markers", markers)).returncode == 1
