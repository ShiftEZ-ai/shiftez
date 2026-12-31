"""Lane 6 rules workbench contract checks.

These checks keep the browser lane aligned with the headless safety and AST model and
catch accidental regressions in the token-only authoring surface before a build.
"""
from pathlib import Path

ROOT = Path(__file__).parents[2]
FEATURE = ROOT / "apps" / "web-v2" / "src" / "features" / "rules-workbench"


def source() -> str:
    return "\n".join(path.read_text() for path in FEATURE.rglob("*.ts*"))


def test_lane6_feature_files_and_safety_lock_exist() -> None:
    expected = {
        "model/safetyLock.ts",
        "model/conditionAst.ts",
        "model/ruleModel.ts",
        "catalogue/rulesCatalogue.tsx",
        "catalogue/Simulator.tsx",
        "editor/ConditionEditor.tsx",
        "editor/RuleLineEditor.tsx",
        "index.tsx",
    }
    assert {path.relative_to(FEATURE).as_posix() for path in FEATURE.rglob("*.ts*")} >= expected
    safety = (FEATURE / "model/safetyLock.ts").read_text()
    assert "ALWAYS_MANDATORY_KINDS" in safety
    assert "assertSafetySeverity" in safety
    assert "rest_after_duty_run" in safety


def test_lane6_workbench_surfaces_and_ast_contracts_are_present() -> None:
    text = source()
    for label in ("Which rule applies?", "Rules explained", "Rules pack", "Blueprint drift", "Review diff", "Per-person relaxation", "Add relative condition"):
        assert label in text
    for symbol in ("serializeCondition", "deserializeCondition", "evaluateCondition", "resolveOperands", "effectiveDate", "resolveRuleLines", "detectConflicts", "blueprintDrift"):
        assert symbol in text


def test_lane6_token_and_csp_guards() -> None:
    text = source()
    assert "disabled:opacity-" not in text
    assert "dangerouslySetInnerHTML" not in text
    assert "<input type=\"date\"" not in text
    assert "<input type='date'" not in text
    assert "style=" not in text
    assert "fetch(" not in text


def test_lane6_safety_kinds_and_permissions_match_canonical_contract() -> None:
    from packages.contracts.schemas import ALWAYS_MANDATORY_KINDS, PERMISSIONS

    safety = (FEATURE / "model" / "safetyLock.ts").read_text()
    start = safety.index("new Set([")
    end = safety.index("]) as ReadonlySet<string>", start)
    browser_kinds = {
        item.strip().strip("'")
        for item in safety[start + len("new Set(["):end].replace("\n", "").split(",")
        if item.strip()
    }
    assert browser_kinds == set(ALWAYS_MANDATORY_KINDS)
    text = source()
    for permission in ("rule.propose", "exception.create"):
        assert permission in PERMISSIONS
        assert permission in text
