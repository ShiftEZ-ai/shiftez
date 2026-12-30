import logging
from pathlib import Path

import pytest
from pydantic import ValidationError

from apps.api.auth import Actor
from apps.api.services.rum import record
from packages.contracts.schemas import RumSample


def sample(**overrides):
    value = {"build": "abc123", "sample_rate": 10,
             "metrics": [{"name": "lcp", "value": 1200.5, "route": "home", "status": "ok"}]}
    value.update(overrides)
    return value


def test_rum_contract_is_strict_and_bounded():
    with pytest.raises(ValidationError):
        RumSample.model_validate({**sample(), "metrics": [{"name": "secret", "value": 1}]})
    with pytest.raises(ValidationError):
        RumSample.model_validate({**sample(), "metrics": [{"name": "lcp", "value": 1}] * 21})
    with pytest.raises(ValidationError):
        RumSample.model_validate({**sample(), "unexpected": "content"})
    with pytest.raises(ValidationError):
        RumSample.model_validate({**sample(), "build": "person@example.test"})


def test_rum_service_logs_only_allowlisted_values(caplog):
    actor = Actor("00000000-0000-0000-0000-000000000001", "00000000-0000-0000-0000-000000000002",
                  "00000000-0000-0000-0000-000000000003", "Synthetic person", frozenset({"staff"}), None, "session")
    with caplog.at_level(logging.INFO, logger="rota.api.rum"):
        result = record(actor, RumSample.model_validate(sample()), "correlation-123")
    assert result == {"accepted": True}
    message = caplog.records[-1]
    assert message.organisation_id == actor.organisation_id
    assert message.metrics == [{"name": "lcp", "value": 1200.5, "route": "home", "status": "ok"}]
    assert "Synthetic person" not in message.getMessage()
    assert "person@example" not in message.getMessage()


def test_rum_collector_is_sampled_and_content_free():
    source = Path("apps/web/src/rum.ts").read_text()
    assert "Math.random()*100>=SAMPLE_RATE" in source
    assert "/api/telemetry/rum" in source
    assert "location.search" not in source
    assert "document.body" not in source
    assert "querySelectorAll" not in source


def test_alert_config_defines_rum_slo_thresholds():
    config = Path("infra/service/rum-alerts.yml").read_text()
    runbook = Path("infra/service/rum-runbook.md").read_text()
    for metric in ("lcp", "inp", "cls", "route_render", "api_error_rate", "sse_reconnects", "stale_bundle"):
        assert metric in config
    assert "2,500 ms" in runbook and "5%" in runbook
