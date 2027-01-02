"""Content-free browser measurements. Only the serving bundle identifies a build."""
import logging

from apps.api.auth import Actor
from packages.contracts import schemas as s

log = logging.getLogger("rota.api.rum")


def record(actor: Actor, sample: s.RumSample, correlation_id: str, build: str | None) -> dict[str, bool]:
    log.info("rum_sample", extra={
        "organisation_id": actor.organisation_id,
        "correlation_id": correlation_id,
        "build": build,
        "sample_rate": s.RUM_LIMITS["sample_rate"],
        "metrics": [
            {"name": metric.name, "value": round(metric.value, 3), "route": metric.route}
            for metric in sample.metrics
        ],
    })
    return {"accepted": True}
