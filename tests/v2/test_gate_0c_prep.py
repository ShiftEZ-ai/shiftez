"""Static contracts for the Gate 0C v2 runtime surface."""
from pathlib import Path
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
    assert 'QueryClientProvider' in read('main.tsx') and 'startLive' in read('main.tsx')
def test_api_client_has_safety_headers_receipts_and_session_reset():
    client = read('core/api/client.ts')
    for token in ('X-Rota-Client', 'X-CSRF-Token', 'Idempotency-Key', 'UnconfirmedSave', 'checkReceipt', 'clearSession', 'useCommand'):
        assert token in client
def test_shared_ui_regressions_are_wired():
    assert 'returnFocus' in read('ui/primitives/Dialog.tsx')
    assert 'Select all rows' in read('ui/shared/DataTable.tsx')
    assert 'useToasts' in read('ui/primitives/ToastTray.tsx')
    assert (V2 / 'ui' / 'shared' / 'DetailsHost.tsx').exists()
