"""A published follow-up must expose a carried missing-supervisor fault as open (#4874)."""
from packages.domain import validation
from apps.api.services import published_changes

from .test_supervisor_required_override_safety import FIRST, REASON, rule_findings, refused, waived

TRAINEE = "00000000-0000-4000-8000-000000000001"
SHIFT = "duty-unsupervised"
RULE = "rule-max-duties-supervisor"


def test_carried_legacy_missing_supervisor_is_refreshed_as_open_error(monkeypatch):
    """An unrelated amendment retains the finding's duty, while current validation owns its severity."""
    legacy = [{"code": "SUPERVISOR_REQUIRED", "shift_id": SHIFT, "person_id": TRAINEE,
               "rule_id": RULE, "severity": "warning", "detail": {"override_applied": True}}]
    current = {"code": "SUPERVISOR_REQUIRED", "shift_id": SHIFT, "person_id": TRAINEE,
               "rule_id": RULE, "severity": "error", "detail": {}}
    seen = {}

    def evaluate(data, **options):
        seen.update(data=data, options=options)
        return {"findings": [current]}

    monkeypatch.setattr(validation, "evaluate", evaluate)
    refreshed = published_changes._refresh_retained_supervisor_findings(
        {"focus_ids": ["unrelated-duty"], "_published_session_checks": {"unrelated-duty"},
         "person_rule_subjects": set(), "quota_subjects": set(), "shifts": []}, legacy)

    assert refreshed == [current]
    assert seen["data"]["focus_ids"] == [SHIFT]
    assert seen["options"] == {"explain_findings": False, "_skip_rounds": True}


def test_healthy_controls_keep_real_exception_warning_and_mandatory_missing_supervisor_error():
    assert rule_findings((5, None, REASON)) == [waived(5)]
    assert rule_findings((5, None, None), (6, FIRST, REASON)) == [refused(5)]
    assert rule_findings((5, None, None), exception=False) == [refused(5)]
