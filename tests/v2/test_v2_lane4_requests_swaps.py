"""Static and contract checks for the Lane 4 Requests hub."""
import re
from pathlib import Path

from packages.contracts.schemas import PERMISSIONS

ROOT = Path(__file__).parents[2]
FEATURE = ROOT / "apps" / "web-v2" / "src" / "features" / "requests-swaps"


def read(name: str) -> str:
    return (FEATURE / name).read_text()


def test_lane4_has_one_feature_surface_and_regression_tests():
    source = read("index.tsx")
    assert "REQUEST_TABS" in source
    for label in ("Leave", "Wishes", "Overtime", "Swaps & counteroffers", "Availability patterns", "Person-fact approvals"):
        assert label in source or label in read("types.ts")
    assert (FEATURE / "forms.test.tsx").exists()


def test_lane4_uses_command_bus_and_live_impact_refresh():
    source = read("index.tsx")
    api = read("api.ts")
    assert "useCommand" in api and "'/api/commands'" in api
    assert "expected_revision" in api and "target_id" in api
    assert "readRequestDetail" in source
    assert "Live schedule impact" in source
    assert "No decision was made" in source
    assert "pushToast" in source and "Undo" in source


def test_lane4_form_contracts_are_accessible_and_non_native_dates():
    source = read("forms.tsx")
    assert "date-fns" in source and "@date-fns/tz" in source
    assert 'type="date"' not in source
    assert "required ? 'required' : 'optional'" in source
    assert 'aria-invalid' in source
    assert 'private_reason' in source and 'availability_pattern.propose' in source
    assert 'swap.offer' in source and 'overtime_availability' in source
    assert '<Bdi' not in source  # dynamic record text is guarded in the hub, not in form labels


def test_lane4_uses_only_canonical_permissions():
    source = read("index.tsx")
    assert "requests:create" not in source
    assert "requests:decide" not in source
    permission_literals = set(
        re.findall(r"(?:createPermission|decisionPermission)\s*=\s*['\"]([^'\"]+)", source)
    )
    permission_literals.update(re.findall(r"\b(?:wish\.create|availability_pattern\.propose|request\.decide|availability_pattern\.decide)\b", source))
    assert permission_literals
    assert permission_literals <= set(PERMISSIONS)
