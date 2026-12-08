# Phase 1 DevOps Retrospective

Phase 1 built and checked a safer delivery and operations path for OrderLab. The work covered releases, infrastructure, capacity, data changes, alerts, and recovery.

| Week | Work completed | Evidence |
| --- | --- | --- |
| 1 | Set up a release flow with OIDC, immutable image digests, build provenance, and promotion between environments. | The merged pipeline records the image and its provenance through promotion. |
| 2 | Added Terraform environment and state setup, write-only secrets, and scoped roles. | Infrastructure and access changes are defined in the repository. |
| 3 | Improved shutdown, service capacity, and database connection pooling. | At 150 requests per second, p95 latency fell from 98.62 ms to 6.75 ms and dropped requests fell from 62 to 0. CPU throttling fell from 80.6% to 0%; database pool p95 fell from 13,118 ms to 26 ms. The shutdown check had zero failures. |
| 4 | Checked healthy and failed rollouts, backfills, and retry safety. | The healthy rollout handled 3,001 requests with 0% errors and 11.45 ms p95 latency. A failed rollout recovered in 39 seconds. The backfill left 0 null rows, and keyed retries created 0 duplicate records. |
| 5 | Added trace correlation, SLO alert rules and tests, a recovery drill, and an operations runbook. | The trace exercise followed one slow order across two services. The alert mission passed 5/5 scenarios. The local restore measured 13.642 seconds RTO and 240.269 seconds RPO, within the 900-second and 300-second targets. |

The strongest results came from measured checks: the service handled the Week 3 load with much lower latency and no dropped requests, the Week 4 rollout and data checks passed, and the Week 5 restore met its stated lab targets. Together, these changes made releases and operations easier to check and recover.

These results describe the local training environment. They do not prove production service levels or point-in-time recovery. The first-update time in the blind incident exercise was not measured, and no postmortem was written.
