"""Static contracts for the Gate 0C v2 runtime surface."""
from pathlib import Path

import pytest

# The contract check runs in a subprocess, so the recorded file use never connects it to a route or a schema.
pytestmark = pytest.mark.invariant(guards=(
    "apps/api/", "packages/contracts/", "apps/web-v2/", "scripts/generate_web_v2_contracts.py"))
ROOT = Path(__file__).parents[2]
V2 = ROOT / 'apps' / 'web-v2' / 'src'
def read(path: str) -> str:
    return (V2 / path).read_text()
def test_runtime_has_explicit_routes_and_bootstrap():
    manifest = read('routes/manifest.tsx')
    assert 'routeManifest' in manifest and 'featureSlots' in manifest
    assert "'/schedule'" in manifest and "'/rules'" in manifest
    assert 'ROUTE_ALIASES' in manifest and "'/v2'" in manifest
    assert (V2 / 'routes' / 'RouterProvider.tsx').exists()
    app = read('App.tsx')
    assert 'QueryClientProvider' in app and 'DirectionProvider' in app
    assert 'AppShell' in app and 'ToastTray' in app and 'DetailsHost' in app and 'RouterProvider' in app
    assert 'startLive' in app
    assert 'import.meta.glob' not in manifest and 'runtime-generated' not in manifest

def test_feature_lanes_have_one_explicit_slot_module_each():
    lanes = ('auth-home-inbox', 'configuration-access-system', 'people-programmes-insights', 'requests-swaps', 'schedule-workbench', 'rules-workbench')
    for lane in lanes:
        module = V2 / 'features' / lane / 'index.tsx'
        assert module.exists(), lane
        assert 'export default function' in module.read_text()
def test_api_client_has_safety_headers_receipts_and_session_reset():
    client = read('core/api/client.ts')
    for token in ('X-Rota-Client', 'X-CSRF-Token', 'Idempotency-Key', 'UnconfirmedSave', 'checkReceipt', 'clearSession', 'useCommand'):
        assert token in client
def test_shared_ui_regressions_are_wired():
    assert 'returnFocus' in read('ui/primitives/Dialog.tsx')
    assert 'Select all rows' in read('ui/shared/DataTable.tsx')
    assert 'useToasts' in read('ui/primitives/ToastTray.tsx')
    assert (V2 / 'ui' / 'shared' / 'DetailsHost.tsx').exists()

def test_generated_contracts_are_current():
    import subprocess
    result = subprocess.run(
        ['python', 'scripts/generate_web_v2_contracts.py', '--check'],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


def test_route_capabilities_are_server_permissions():
    import re
    from packages.contracts.schemas import PERMISSIONS
    manifest = read('routes/manifest.tsx')
    capabilities = re.findall(r"(?:true|false), '([a-z][a-z0-9_]*\.[a-z0-9_.]+)'", manifest)
    assert capabilities
    assert set(capabilities) <= set(PERMISSIONS)
