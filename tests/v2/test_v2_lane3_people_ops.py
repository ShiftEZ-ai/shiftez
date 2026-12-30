"""Regression checks for the Lane 3 web-v2 ownership surface."""

from pathlib import Path


ROOT = Path(__file__).parents[2]
FEATURE = ROOT / "apps/web-v2/src/features/people-programmes-insights"


def source() -> str:
    return "\n".join(path.read_text() for path in FEATURE.glob("*.tsx") if not path.name.endswith(".test.tsx"))


def test_lane3_exports_all_capability_surfaces() -> None:
    text = source()
    for marker in ("PeoplePage", "PersonHub", "RotationBoard", "FairnessPage", "WorkloadPage", "ExportsPage", "BulkChange", "SheetEditor"):
        assert marker in text


def test_lane3_uses_shared_api_client_and_safety_markers() -> None:
    text = source()
    assert "../../core/api/client" in (FEATURE / "api.ts").read_text()
    assert "disabledWhy" in text
    assert "<Bdi>" in text
    assert "<Legend" in text
    assert "data-lg" not in text  # Legend owns the marker and keeps the source of truth in one place.
    assert "fetch(" not in text


def test_lane3_has_no_raw_palette_or_inline_style_classes() -> None:
    text = source()
    assert "style=" not in text
    for palette in ("slate-500", "gray-500", "red-500", "blue-500", "green-500", "yellow-500", "purple-500"):
        assert palette not in text
    assert "disabled:opacity-" not in text


def test_lane3_permissions_use_contract_names() -> None:
    import re

    from packages.contracts.schemas import PERMISSIONS

    text = source()
    invented = re.findall(r"['\"]([a-z][a-z0-9_-]*:[a-z0-9_.-]+)['\"]", text)
    assert invented == []
    permission_strings = set(re.findall(r"['\"]([a-z][a-z0-9_-]*(?:\.[a-z0-9_-]+)+)['\"]", text))
    assert permission_strings
    assert permission_strings <= set(PERMISSIONS)
