# Frontend RUM runbook

Use the alert's organisation and bounded route bucket to compare the affected build with the previous build. Samples contain no page content or person identifiers.

| Signal | Threshold | First action |
| --- | --- | --- |
| LCP p75 | over 2,500 ms for 15 minutes with 20 samples | Compare the build and route bucket, then inspect asset and API timing. |
| INP p75 | over 200 ms for 15 minutes with 20 samples | Reproduce the route bucket and inspect long tasks in the affected build. |
| CLS p75 | over 0.1 for 15 minutes with 20 samples | Compare layout changes in the affected build and check fonts and image dimensions. |
| API error rate | over 5% for 10 minutes with 20 samples | Check API health and error-rate alerts before rolling back the web build. |
| SSE reconnects | over 3 per sample for 10 minutes with 20 samples | Check API availability and proxy connection timeouts. |
| Stale bundle rate | over 2% for 15 minutes with 20 samples | Check asset deployment parity and cache headers. |

Do not request client payloads or add identifiers while investigating. If a metric is malformed, fix the producer or contract and keep the intake rejecting it.
