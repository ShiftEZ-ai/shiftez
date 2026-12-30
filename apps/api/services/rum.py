"""Privacy-safe sampled browser RUM intake.

Samples are validated at the contract boundary and emitted as bounded structured
records. They are deliberately not persisted because the intake contains no
support content, account fields, or client-generated identifiers.
"""
import logging

from apps.api.auth import Actor
from packages.contracts import schemas as s

log = logging.getLogger("rota.api.rum")


def record(actor: Actor, sample: s.RumSample, correlation_id: str) -> dict[str, bool]:
    # Keep tenant context for aggregation while omitting identity, route text,
    # browser details, and every client-supplied value outside the allowlist.
    log.info("rum_sample", extra={
        "organisation_id": actor.organisation_id,
        "correlation_id": correlation_id,
        "build": sample.build,
        "sample_rate": sample.sample_rate,
        "metrics": [
            {"name": metric.name, "value": metric.value, "route": metric.route, "status": metric.status}
            for metric in sample.metrics
        ],
    })
    return {"accepted": True}
