from pathlib import Path


ROOT = Path(__file__).parents[2]
FEATURE = ROOT / "apps/web-v2/src/features/auth-home-inbox"


def test_lane_one_isolated_to_owned_feature_and_regression_test():
    assert (FEATURE / "index.tsx").exists()
    assert (FEATURE / "views.tsx").exists()
    assert (FEATURE / "api.ts").exists()


def test_lane_one_uses_api_client_and_scoped_keys():
    source = "\n".join(path.read_text() for path in list(FEATURE.glob("*.tsx")) + list(FEATURE.glob("*.ts")))
    assert "from '../../core/api/client'" in source
    assert "scopedKey" in source
    assert "fetch(" not in source.replace("refetch(", "")


def test_lane_one_accessible_auth_copy_and_busy_state():
    source = (FEATURE / "views.tsx").read_text()
    assert "Signing in…" in source
    assert "Retry-After" in source
    assert "role=\"alert\"" in source
