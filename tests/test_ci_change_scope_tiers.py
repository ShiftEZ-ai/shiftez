"""Unit tests for PR fast-path tier classification in scripts/ci_change_scope.py."""
from __future__ import annotations

import pytest

from scripts import ci_change_scope


@pytest.mark.parametrize(
    "paths",
    [
        ["README.md"],
        ["DELIVERY.md"],
        ["DESIGN.md", "AGENTS.md"],
        ["docs/user-guide.md"],
        ["docs/design/diagram.svg", "docs/notes.txt"],
        [".github/pull_request_template.md"],
        ["./README.md"],
    ],
)
def test_docs_only_paths_classify_as_docs_only(paths: list[str]) -> None:
    assert ci_change_scope.classify_pr_tier(paths) == ci_change_scope.PR_TIER_DOCS_ONLY
    scope = ci_change_scope.classify_changed_paths(paths)
    assert scope.deployable_changed is False


@pytest.mark.parametrize(
    "paths",
    [
        ["tests/test_client_draft_window.py"],
        ["./tests/test_about.py"],
        ["tests/test_about.py", "tests/test_version.py"],
        ["tests/v2/test_gate_0c_prep.py"],
        ["tests/test_client_draft_window.py", "README.md"],
        ["tests/test_browser_schedule.py", "docs/notes.md"],
    ],
)
def test_isolated_test_paths_classify_as_tests_only(paths: list[str]) -> None:
    assert ci_change_scope.classify_pr_tier(paths) == ci_change_scope.PR_TIER_TESTS_ONLY
    scope = ci_change_scope.classify_changed_paths(paths)
    assert scope.deployable_changed is False


@pytest.mark.parametrize(
    "paths",
    [
        # Empty or malformed inputs always fail closed.
        [],
        [""],
        ["   "],
        ["."],
        ["./"],
        ["../README.md"],
        ["docs/../apps/api/main.py"],
        ["/etc/passwd"],
        ["/etc/foo.md"],
        ["/tests/test_about.py"],
        ["tests/./test_browser.py"],
        ["tests//test_browser.py"],
        ["./tests/./test_browser.py"],
        ["docs/./notes.md"],
        ["docs//notes.md"],
        ["tests/test_about.py/."],
        [r"apps\api\README.md"],
        [r"tests\test_about.py"],
        ["docs/notes.md\x00"],
        ["tests/test_about.py\n"],
        ["tests/test_about.py\t"],
        # Shared test infrastructure and helpers never enter tests_only.
        ["tests/conftest.py"],
        ["tests/v2/conftest.py"],
        ["tests/unit_seed.py"],
        ["tests/browser_seed.py"],
        ["tests/test_browser.py"],
        ["tests/clock_support.py"],
        ["tests/calendar_feed_support.py"],
        ["tests/test_foo_seed.py"],
        ["tests/test_foo_support.py"],
        ["tests/undo_cases.py"],
        ["tests/overflow_guard.js"],
        ["tests/scenarios/golden/v1/known-gaps.json"],
        # Runtime, domain, contracts, migrations, config, scripts, and workflows fail closed.
        ["apps/api/services/home.py"],
        ["apps/api/services/policies.py"],
        ["apps/web/src/app.ts"],
        ["apps/web/README.md"],
        ["packages/domain/cp_sat.py"],
        ["packages/contracts/tenancy.py"],
        ["migrations/versions/0186_payment_provider.py"],
        ["migrations/README.md"],
        ["infra/Dockerfile"],
        ["requirements/test.lock"],
        ["scripts/ci_select_tests.py"],
        ["pyproject.toml"],
        ["alembic.ini"],
        ["package.json"],
        [".github/workflows/ci.yml"],
        ["docs/helper.py"],
        ["docs/config.json"],
        # Mixed runtime + docs/tests always fail closed to standard.
        ["README.md", "apps/api/services/home.py"],
        ["tests/test_client_draft_window.py", "apps/web/src/app.ts"],
        ["tests/test_mandatory_safety_rules.py", "packages/domain/validation.py"],
        ["tests/test_about.py", "tests/conftest.py"],
        ["tests/test_about.py", "migrations/env.py"],
    ],
)
def test_runtime_config_infra_and_malformed_paths_fail_closed_to_standard(paths: list[str]) -> None:
    assert ci_change_scope.classify_pr_tier(paths) == ci_change_scope.PR_TIER_STANDARD


def test_submodule_change_fails_closed_to_standard() -> None:
    assert ci_change_scope.classify_pr_tier(
        ["README.md"],
        submodule_paths=["vendor/sub"],
    ) == ci_change_scope.PR_TIER_STANDARD


@pytest.mark.parametrize(
    "unsafe_path",
    [
        "tests/./test_browser.py",
        "tests//test_browser.py",
        "/etc/foo.md",
        "/tests/test_about.py",
        r"apps\api\README.md",
        "tests/test_about.py\t",
    ],
)
def test_direct_path_predicates_reject_unsafe_paths(unsafe_path: str) -> None:
    assert ci_change_scope.is_docs_only_path(unsafe_path) is False
    assert ci_change_scope.is_isolated_test_path(unsafe_path) is False
