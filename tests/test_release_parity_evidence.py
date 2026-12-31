"""Release identity and approval evidence stay redacted and backward compatible."""

from apps.api.services.approved_rules import _rule_receipt, recorded
from apps.api.version import __version__, release_evidence
from packages.contracts.schemas import RotaCauseSummary, RotaSummary, WorkerSummary


def test_release_evidence_is_a_redacted_immutable_release_identity(monkeypatch):
    monkeypatch.setenv("ROTA_BUILD_COMMIT", "0123456789abcdef0123456789abcdef01234567")
    monkeypatch.setenv("ROTA_IMAGE_DIGEST", "registry.invalid/private/app@sha256:" + "a" * 64)
    monkeypatch.setenv("ROTA_BUILD_DATE", "2030-01-02T03:04:05Z")
    monkeypatch.setenv("ROTA_DEV_BUILD", "synthetic-dev-build")
    value = release_evidence()

    assert value == {
        "release": f"{__version__}+0123456",
        "commit": "0123456",
        "image_digest": "sha256:" + "a" * 12,
    }
    assert "private" not in str(value) and "2030-01-02" not in str(value)


def test_rule_changes_keep_legacy_shape_when_release_evidence_is_absent():
    found = {
        "state": "changed",
        "changed": [{"id": "rule-1", "revision": 2, "name": "Synthetic rule", "change": "changed"}],
        "not_checked": [],
    }
    assert recorded(found) == {
        "state": "changed",
        "changed": [{"id": "rule-1", "revision": 2, "change": "changed"}],
    }


def test_rule_receipt_handles_missing_or_malformed_policy_definition():
    removed = _rule_receipt({'id': 'r1', 'revision': 1, 'change': 'removed'})
    malformed = _rule_receipt({'id': 'r1', 'revision': 1}, {'definition': None})

    assert removed['predecessor_ids'] == []
    assert malformed['predecessor_ids'] == []
    assert malformed['impact_summary']['safety'] is False


def test_release_evidence_is_supported_on_rota_summary_contracts():
    field = RotaSummary.model_fields["release_evidence"]
    assert field.default_factory is not None and field.default_factory() == {}
    assert "release_evidence" not in RotaCauseSummary.model_fields
    assert "release_evidence" not in WorkerSummary.model_fields


def test_api_replies_identify_the_redacted_release(h):
    from apps.api.version import build

    response = h.client("staff").get("/api/pulse")
    assert response.status_code == 200
    assert response.headers["X-ShiftEZ-Release"] == build()["release"]
