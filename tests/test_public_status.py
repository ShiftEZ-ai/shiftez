"""The public status projection is small, allowlisted, and free of operator text."""

from apps.api.services import public_status


def test_projection_maps_allowlisted_health_states_and_omits_file_contents(tmp_path):
    health = tmp_path / "health.txt"
    health.write_text("degraded\noperator: db-10-0-0-7\n", encoding="utf-8")

    result = public_status.projection(str(tmp_path))

    assert result["status"] == "degraded"
    assert result["services"] == [{"name": "ShiftEZ application", "status": "degraded"}]
    assert "db-10-0-0-7" not in str(result)
    assert result["incidents"] == []
    assert result["maintenance"] == []


def test_projection_fails_closed_for_missing_or_unrecognised_health(tmp_path):
    assert public_status.projection(str(tmp_path))["status"] == "unknown"
    (tmp_path / "health.txt").write_text("private incident details", encoding="utf-8")
    assert public_status.projection(str(tmp_path))["status"] == "unknown"


def test_status_shell_uses_external_assets_and_has_no_inline_code(tmp_path):
    shell = public_status.html(str(tmp_path))

    assert 'href="/assets/status.css"' in shell
    assert 'src="/assets/status.js"' in shell
    assert "<style" not in shell
    assert "<script>" not in shell
    assert "Checking current service health" in shell
