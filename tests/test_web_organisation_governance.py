"""Small contract-level checks for the lazy organisation governance surface."""

from pathlib import Path

SOURCE = (Path(__file__).parents[1] / 'apps/web/src/organisation_governance.ts').read_text(encoding='utf-8')


def test_governance_uses_the_canonical_lifecycle_contracts():
    for endpoint in (
        '/api/organisation/compliance-floors',
        '/api/organisation/policy-blueprints',
        '/activate',
        '/retire',
        '/restore',
        '/publish',
        '/archive',
    ):
        assert endpoint in SOURCE
    assert 'phoneQuery.matches' in SOURCE
    assert 'desktopNotice' in SOURCE
    assert 'data-governance-hierarchy' in SOURCE


def test_archived_blueprint_restore_is_explicitly_blocked_until_the_api_exists():
    assert 'Restore requires an API endpoint' in SOURCE
    assert 'policy-blueprints/${encodeURIComponent(blueprint.id)}/restore' not in SOURCE


def test_effective_view_exposes_all_inheritance_states_and_floor_locks():
    assert "label:'Inherited'" in SOURCE
    assert "label:'Overridden'" in SOURCE
    assert "label:'Locked by floor'" in SOURCE
    assert 'effectiveValues' in SOURCE
    assert 'data-effective-values' in SOURCE

