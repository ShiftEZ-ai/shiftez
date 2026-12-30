"""Static contract checks for the v2 Schedule Workbench lane."""
from pathlib import Path

ROOT = Path(__file__).parents[2]
FEATURE = ROOT / "apps" / "web-v2" / "src" / "features" / "schedule-workbench"


def test_lane5_has_headless_model_and_modular_surfaces() -> None:
    for path in (
        FEATURE / "model" / "viewStore.ts",
        FEATURE / "model" / "dimensionEngine.ts",
        FEATURE / "model" / "freshnessGuard.ts",
        FEATURE / "model" / "issueRollup.ts",
        FEATURE / "model" / "editReducer.ts",
        FEATURE / "views" / "ScheduleGrid.tsx",
        FEATURE / "interactions" / "bench.tsx",
        FEATURE / "interactions" / "dnd.tsx",
        FEATURE / "workflows" / "autoSchedule.ts",
        FEATURE / "workflows" / "draftLifecycle.ts",
        FEATURE / "workflows" / "printExport.ts",
    ):
        assert path.exists(), path


def test_lane5_safety_invariants_are_explicit() -> None:
    freshness = (FEATURE / "model" / "freshnessGuard.ts").read_text()
    issues = (FEATURE / "model" / "issueRollup.ts").read_text()
    solver = (FEATURE / "workflows" / "autoSchedule.ts").read_text()
    assert "outOfDate" in freshness and "waitMark" in freshness
    assert "carryIssues" in issues and "worstSeverity" in issues
    assert "OPTIMAL" in solver and "FEASIBLE" in solver and "INFEASIBLE" in solver and "UNKNOWN" in solver


def test_lane5_does_not_use_inline_styles_or_raw_fetch() -> None:
    source = "\n".join(path.read_text() for path in FEATURE.rglob("*.ts*"))
    assert "style=" not in source
    assert "fetch(" not in source


def test_lane5_uses_live_api_and_canonical_permissions() -> None:
    source = "\n".join(path.read_text() for path in FEATURE.rglob("*.ts*"))
    assert "DEMO_SNAPSHOT" not in source
    assert "Alex Morgan" not in source
    assert "Sam Lee" not in source
    assert "/api/workspaces" in source and "/api/schedule/sessions" in source
    assert "/api/planner/fill-options" in source and "/api/commands" in source
    contracts = (ROOT / "packages" / "contracts" / "schemas.py").read_text()
    for permission in ("planning.draft", "workspace.publish", "workspace.archive", "shift.create", "shift.update", "shift.action", "schedule.read_team"):
        assert f"'{permission}'" in contracts or f'"{permission}"' in contracts
