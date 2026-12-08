# OrderLab operational runbook

## Establish impact and preserve evidence

1. Record start time, environment, changed image/configuration, affected endpoint, and whether data correctness may be affected.
2. Check `python3 scripts/lab.py status`, `/health/live`, and `/health/ready`.
3. Inspect `docker compose logs --since 10m api payments`. Use the response's `X-Trace-ID` in Grafana Explore: Tempo for the trace, Loki `{service_name="orders-api"} | trace_id="<id>"` for its logs, and latency exemplars for the bucket it landed in.
4. Open the Grafana dashboard: compare traffic, p95, error ratio, and dependency attempts. Inspect Prometheus targets before concluding missing metrics mean zero errors.
5. Send the first status update within 10 minutes of the start, using the template below. Avoid claiming a cause before testing it.

## Roles

| Role | Owns | Solo drill |
|---|---|---|
| Incident commander | Severity, decisions, handover, when to declare recovery | You |
| Operations lead | Diagnosis and mitigation commands; the only person changing the system | You, announcing each change in the timeline first |
| Communications lead | Status updates on schedule, even when nothing changed | `incident.py update` |
| Scribe | Timestamped timeline of observations, changes and decisions | `incident.py update` |

Hand a role over explicitly: name, current state, next update time.

## Status update template

```text
[HH:MM UTC] orders-api incident, update N
Impact: <who and what is affected, with a number: error ratio, p95, failing endpoint>
Since: <start time>; detected by <alert or observation>
Evidence: <metric, trace or log that supports the current hypothesis>
Mitigation: <done / in progress / next action>
Data: <correctness confirmed / at risk / unknown>
Next update: <HH:MM UTC, at most 30 min away>
```

The first update states impact and next update time even when the cause is unknown.

## Triage queries

| Signal | Query |
|---|---|
| Traffic | `sum by (route, status) (rate(orderlab_requests_total{service="orders-api"}[1m]))` |
| Errors | `orders:availability_errors:ratio_rate5m` and the `OrdersFastBurn` / `OrdersSlowBurn` alerts |
| Latency | `histogram_quantile(0.95, sum by (le) (rate(orderlab_request_duration_seconds_bucket{route="/orders"}[1m])))` |
| Dependency attempts | `sum by (outcome) (rate(orderlab_dependency_attempts_total[1m]))`; attempts above request rate mean retry amplification |
| Payment circuit breaker | `orderlab_breaker_state{state="open"}` and `rate(orderlab_breaker_rejections_total[1m])`; open state sheds payment calls until a half-open probe succeeds |
| Saturation | `orderlab_db_pool_connections{service="orders-api"}` by `state`; `waiting` above 0 with `in_use` at `max` is pool exhaustion |
| Version | `curl -s localhost:8000/version` and Loki `{service_name="orders-api"} \|= "started"` |
| Logs for one request | Loki `{service_name="orders-api"} \| trace_id="<id>"` |
| Slow or failed traces | Tempo TraceQL `{resource.service.name="orders-api" && (duration > 400ms \|\| status = error)}` |

`/health/live` only checks the process; `/health/ready` checks the database. A database outage must turn readiness red without failing liveness, or restarts make the incident worse.

## Mitigate first

| Hypothesis | Mitigation | Verify |
|---|---|---|
| Slow dependency, retries amplifying load | `python3 scripts/lab.py fault payments '{}'`; the process-local breaker allows one probe after one second; repeat the original idempotency key after recovery | Breaker returns to `closed`, dependency attempts fall back to the request rate, and 503s stop |
| Bad rollout | Redeploy the previous version: `docker compose up -d --no-deps --force-recreate --pull never api`; in Kubernetes, `kubectl argo rollouts abort api -n orderlab-<env>` during a canary, `kubectl argo rollouts undo api -n orderlab-<env>` after promotion | `/version` shows the previous version; error ratio returns to baseline |
| Resource exhaustion | Remove the slow work: `python3 scripts/lab.py fault api '{}'`; shed load before resizing the pool | `waiting` returns to 0; p95 below 400 ms |
| Data loss or corruption | Restore into the isolated target: `python3 scripts/lab.py restore <newest backups/*.dump>` | Hash match, newest recovered transaction, read and write succeed |

Record each change in the timeline before making it. Mitigate before the root cause is proven; keep evidence (logs, trace ids, `/admin/faults`, `/version`) before restarting anything.

## Blind incident drill

`make incident` starts 12 clients of steady traffic, then after 60 seconds injects one of three hidden scenarios: a slow dependency with retry amplification, a bad rollout, or database pool exhaustion. A mentor can pick one with `python3 scripts/incident.py start --scenario <name>`.

```bash
make incident
python3 scripts/incident.py update "Impact: ... Next update: ..."
python3 scripts/incident.py resolve
```

`resolve` refuses to close the incident until 200 probe orders succeed with p95 under 400 ms under the same traffic. It then stops the traffic, confirms a new order, reveals the scenario and writes `evidence/week5-incident/incident-<start>.json` with the time to first update and to verified recovery. Write the review from [the postmortem template](incidents/postmortem-template.md).

## Common cases

| Symptom | Discriminating evidence | Local action |
|---|---|---|
| Repeated 503 and many dependency attempts | Stub fault settings, client spans/outcomes | Fix dependency/fault; repeat the original key to resume pending orders |
| High latency plus pool acquisition failures | `/admin/pool`, `db_hold_ms`, trace time in confirmation | Remove the hold/slow call, lower offered concurrency, retest before resizing |
| Liveness healthy, readiness 503 | Readiness fault or actual database connectivity | Correct fault/DB; don't restart healthy processes to mask a dependency failure |
| High errors immediately after release | Compare image/version and before/after load | Evaluate compatibility, revert the previous image, verify a business operation |
| Caller timed out but DB shows confirmed | Same-key replay, unique payment count | Retry the same key and unchanged payload, never invent a new operation key |
| No metrics or very low traffic | Scrape status, absent/low-traffic alerts | Treat SLO as unknown; repair telemetry or gather a valid sample |

Fault inspection uses the generated token. The CLI can reset both services safely: `python3 scripts/lab.py reset-faults`. It will not repair an actual stopped database; start that service and wait for readiness if the mentor stopped it.

## Recovery verification

- Re-read the affected order and check its payment relationship.
- Confirm the expected image/version is running.
- Run a fresh business operation and a same-key replay.
- Verify latency/error behavior under comparable load.
- For data recovery, keep `make backup-schedule` running, then `lab.py restore <newest archive>`; `make dr-drill` rehearses the worst case; inspect hashes and measured targets, not merely the presence of a dump file.
- Replication is not a backup: a synchronous replica copies a bad migration or a mass delete within milliseconds. Only point-in-time backups meet RPO against logical corruption.

Do not drop/recreate the main volume as an incident shortcut. The restore drill has a separate target and port specifically to preserve source evidence.

## Escalation and incident review

Escalate to the mentor if the rollback crosses a schema/data compatibility boundary, the payment/order relationship cannot be explained, or repeated intervention risks losing evidence. Handover must identify the current owner, next update, current state, and remaining uncertainty.

Write the review within two working days from [the postmortem template](incidents/postmortem-template.md): blameless, with at least three prevention actions that each have an owner and a verification condition.
