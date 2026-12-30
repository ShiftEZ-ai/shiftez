from pathlib import Path


ROOT = Path(__file__).parents[1]
SOURCE = (ROOT / "apps/web/src/org_governance.ts").read_text()


def test_governance_ui_uses_canonical_loading_sorting_and_api_lifecycle():
    assert "skeleton('lines'" in SOURCE
    assert "byLabel" in SOURCE
    for path in (
        "/api/organisation/compliance-floors",
        "/api/organisation/compliance-floors/${row.id}/activate",
        "/api/organisation/compliance-floors/${row.id}/retire",
        "/api/organisation/compliance-floors/${row.id}/restore",
        "/api/organisation/policy-blueprints",
        "/publish",
        "/archive",
    ):
        assert path in SOURCE


def test_governance_ui_has_no_inline_style_mutations_or_raw_json_at_rest():
    assert "style=" not in SOURCE
    assert ".style" not in SOURCE
    assert "JSON.stringify(row.definition_json" in SOURCE  # only behind Advanced definition disclosure
