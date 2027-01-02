# Frontend RUM runbook

Select JSON logs with `logger=rota.api.rum` and `message=rum_sample`. Expand `metrics[]` into observations
at `ts` and group by `organisation_id` and `build` (the server's current asset digest, null on API-only hosts).
A stale tab can run an earlier bundle. Never interpret the digest as proof of the client version.
Count observations of each `name`, including zeros, and aggregate their `value`. Each alert requires at least
20 observations in its window. Use the bounded `route` for drill-down. Discard `correlation_id` before aggregation.

| Signal | Threshold | First action |
| --- | --- | --- |
| `lcp` p75 | over 2,500 ms in 15 minutes | Inspect asset and API timing on the landing page. |
| `inp` p75 | over 200 ms in 15 minutes | Reproduce slow interactions and examine long tasks. |
| `cls` p75 | over 0.1 in 15 minutes | Check layout shifts, fonts and image dimensions. |
| `route_render` p75 | over 1,000 ms in 15 minutes | Compare completed page draws by route, excluding redraws. |
| `api_error_rate` mean | over 5% in 10 minutes | Check API health and network failures. Each measured request contributes 0 or 1. |
| `sse_reconnects` mean | over 3 per window in 10 minutes | Check stream availability and proxy timeouts. |
| `stale_bundle` mean | over 2% of windows in 15 minutes | Check deployment parity and asset cache headers. |

The collector samples 10% of eligible authenticated page loads (`sample_rate` in percent).
Web Vitals use the landing route and the first finalized report per visit. Stream and stale counts cover
one minute or the partial window ending when a page hides. A resumed stream counts once. A stale window
scores 1 only when the app offers or attempts recovery from a known bundle mismatch.

Treat missing observations as unknown. Check intake 4xx responses and build availability before interpreting
a drop. Keep investigation data synthetic and leave request bodies, user identifiers and URLs out of alerts.
