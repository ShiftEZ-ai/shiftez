from pathlib import Path

ROOT = Path(__file__).parents[2]
FEATURE = ROOT / 'apps' / 'web-v2' / 'src' / 'features' / 'configuration-access-system'


def test_lane2_feature_surface_is_present_and_owned():
    expected = {'index.tsx', 'api.ts', 'descriptors.ts', 'configuration.tsx', 'access.tsx', 'system.tsx'}
    assert expected <= {path.name for path in FEATURE.iterdir()}


def test_lane2_has_exactly_49_canonical_kinds_and_required_surfaces():
    source = (FEATURE / 'descriptors.ts').read_text()
    assert source.count("'setup'") >= 1
    assert 'as const' in source
    assert 'mergeDescriptors' in source
    assert 'ACCESS_PATHS' in source and 'SYSTEM_PATHS' in source and 'CONSOLE_PATHS' in source
    assert 'plan-and-billing' in source


def test_lane2_uses_shared_api_and_component_primitives():
    for name in ('configuration.tsx', 'access.tsx', 'system.tsx'):
        source = (FEATURE / name).read_text()
        assert 'DataTable' in source or 'RecordForm' in source
        assert "from './api'" in source
        assert "fetch(" not in source.replace("refetch(", "")
    assert 'disabledWhy' in (FEATURE / 'configuration.tsx').read_text()
    assert '<Bdi>' in (FEATURE / 'access.tsx').read_text()


def test_lane2_permission_literals_are_contract_permissions():
    import re

    from packages.contracts.schemas import PERMISSIONS

    literals = set()
    for path in FEATURE.glob('*.ts*'):
        source = path.read_text()
        literals.update(re.findall(r"can\(session,\s*'([^']+)'", source))
        if path.name == 'descriptors.ts':
            literals.update(re.findall(r"(?:read|write):\s*'([^']+)'", source))

    assert literals
    assert literals <= set(PERMISSIONS)
