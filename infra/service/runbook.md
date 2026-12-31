# Service alerts

Enable one rule file at a time in Prometheus `rule_files`. Scope each set of jobs and its Alertmanager route to **one environment and one operator department**. Do not federate these job names across deployments. These are starting thresholds for validation against representative load. An empty traffic window has no SLO verdict.

| Rule file | Required source |
| --- | --- |
| `readiness.rules.yml` | Configure two Prometheus blackbox exporter HTTP probes, one target each. Use job `shiftez-ready` for `/health/ready` and `shiftez-service` for `/health/service`. Require HTTP 200 over verified TLS and disable redirects. |
| `api.rules.yml` | Requires #5783 with authenticated internal `/metrics` for each API process under job `shiftez-api`, a sized database pool and classic histogram buckets. Keep the scrape credential separate from the monitor token. |
| `worker.rules.yml` | Requires #5783 with worker metrics including all four `worker_delivery_backlog` series. Leave disabled on versions without them. Enable `ROTA_WORKER_METRICS_PORT` for each long-running job worker and scrape its authenticated loopback `/metrics` from the same network namespace under job `shiftez-worker`. Verify the heartbeat and shared backlog gauges update while idle and test a controlled retry before enabling. |

Use a 30s scrape and evaluation interval. Keep raw series private. Rules aggregate before alerting and never attach organisation, route or instance labels. External Prometheus labels and Alertmanager annotations must also be free of customer data and secrets.

## Delivery

1. Retain independent on-call paging for service or receiver outages and failed notifications. The monitor records incident history in Operations and can itself be down during an incident.
2. Configure Prometheus to send alerts to the internal Alertmanager. Add the matching child route and receiver from [the example](alertmanager.example.yml) alongside existing routing. Use `continue: true` if following sibling routes handle paging. Never replace the default pager with the example's empty receiver.
3. Set the exact HTTPS monitor endpoint. Mount the designated operator department's monitor token read-only at the credentials file path. Never put tokens in labels or URLs. Keep redirects disabled. No department is selected from a notification.
4. Keep grouping by all labels, no truncation and resolved notifications enabled. Each v4 webhook carries one alert. A firing event produces `slo:<alertname>` down and resolution produces up. Repeats with the same source, start and state are duplicates. Only the source, state and a digest are retained. A reopened incident needs a new start time. Check the sender timeline for late arrivals.
5. Exercise a synthetic failure and recovery in isolation. Confirm two incidents and a duplicate receipt on replay. For 401/403 check the token mount and department status, for 413/422 check envelope size, grouping and rule names, for 429 check rate limits and bursts. Inspect delivery failures at the sender. Reconcile missed transitions after recovery and never paste raw payloads into tickets.

Validate before rollout from the repository root.

```sh
promtool check rules infra/service/*.rules.yml
promtool test rules infra/service/service.test.yml
amtool check-config infra/service/alertmanager.example.yml
python -m pytest -q tests/test_service_alerts.py
```

## Readiness

After two minutes of missing probes or failed scrapes, check target discovery and the exporter first. A failed ready probe for two minutes warrants checking process warmup, drain state, database connectivity and migration head. If only service fails, check the job worker heartbeat against its deployment freshness limit and inspect the worker process. Both probes must return 200 again. Service readiness includes database readiness, so a service failure alone cannot identify a worker fault.

## Telemetry

A failed scrape, missing job or absent required series for five minutes pages the operator. Check targets, scrape authorization, pool support and exporter versions. Verify all expected replicas explicitly, including those removed from discovery. Check that counters move under known traffic. Sparse event counters may have no series before the first event. A successful scrape cannot prove retry, traffic attribution or provider instrumentation is working.

## API

Over rolling five-minute windows with at least 100 API requests, page for more than 1% 5xx or open a ticket for fewer than 95% served within one second, sustained for five minutes. Check aggregate route classes, database pressure and recent releases. Compare against a healthy interval and verify recovery with representative traffic.

## Pool

At 90% of configured base pool size for five minutes, inspect checkout delay, slow queries and connection headroom before increasing concurrency. A separate ticket flags over 80% of attributed request traffic from one organisation with at least two active and sustained pool pressure for ten minutes. This is a diagnostic hint. Verify workload cost and fair-share limits privately before attributing impact. Confirm utilisation falls and latency recovers.

## Worker

Match the heartbeat threshold to the deployment's worker freshness limit (default 180 seconds). If any worker exceeds it for two minutes, check that worker's last successful database write and lease renewals. A worker without a first heartbeat reports +Inf. The service probe can stay green while another worker remains healthy.

For queued work older than five minutes sustained for five minutes, check heartbeat, leases, disabled job kinds and capacity. For at least five retry increments in ten minutes sustained for two minutes, inspect failure codes, dependency availability and retry backoff. Confirm the oldest queued age falls and retries cease. Do not replay jobs without checking idempotency.

## Delivery backlog

A nonempty failed email or push backlog for five minutes triggers a page. Five or more deliveries waiting to retry across both channels for ten minutes trigger a ticket. Each worker observes the same backlog. Use the maximum per channel across workers before adding channels. Confirm that all four channel and state combinations report zero when empty, then check for recovery after resolving the failure.

## Provider coverage

On main, inspect department-scoped Operations outbox failed/retry counts, oldest due age and failed jobs. Check provider status and recover delivery before considering any replay. Backlog gauges measure current outbox state. Neither those gauges nor incoming webhook rejections identify provider-specific causes. Provider failure counters and terminal dead-letter metrics still need an exporter. #5789's proposed dead-letter records alone do not expose Prometheus series. No rule claims coverage for those signals.
