# ADR-004 — Observability, SLOs, and recovery

Status: accepted (Week 5)

## Context

Weeks 1–5 establish a release path, runtime capacity, safe data changes, observability, and a tested local recovery path for OrderLab. The Week 5 decisions need to state which signals and objectives are measured, where the local tooling can be used, and which recovery and incident claims remain unproven.

## Decisions

### 1. Correlate local and CI signals with `grafana/otel-lgtm`

Use the pinned `grafana/otel-lgtm` image for local exercises and CI checks. It is not a production observability backend. OTLP logs, Tempo traces, and OpenMetrics exemplars carry the same `trace_id`, allowing one request to be followed across signals without putting request identifiers in metric labels.

The merged trace exercise followed one injected 800 ms order across `orders-api` and `payments-stub`. The client measured 0.846 s and the histogram exemplar measured 0.841 s under the same trace ID. This demonstrates local correlation, not a production retention or alert-delivery guarantee. [PR #19](https://github.com/sdpb/ai-platform-lab/pull/19)

### 2. Define availability and latency SLIs for orders

The availability SLI is `5xx / (2xx + 5xx)` for valid `POST /orders` requests, with a 99.9% objective over 30 days. The latency SLI is the fraction of successful `/orders` responses completed within 0.4 seconds, with a 99% objective. Validation and conflict 4xx responses are excluded from the availability denominator.

The latency histogram has no method label, so `GET /orders` list requests are included in that latency SLI. This is a known measurement limitation, recorded in [the architecture notes](../architecture.md). The local dashboard and Prometheus retention are exercise tooling; they do not demonstrate an observed 30-day objective.

### 3. Alert on multi-window error-budget burn and keep telemetry health separate

Use multi-window, multi-burn-rate tiers for each SLI: page at 14.4× over 1h and 5m, page at 6× over 6h and 30m, and open a ticket at 1× over 3d and 6h. Each tier requires at least 1,000 eligible events in its long window. The availability and latency rules passed 10/10 existing Prometheus scenarios across 21 rules. The standalone checkout mission adds five synthetic scenarios; it passed 5/5 and validates fixture behavior, not live SLO attainment. [PR #20](https://github.com/sdpb/ai-platform-lab/pull/20), [PR #22](https://github.com/sdpb/ai-platform-lab/pull/22)

Low-traffic and missing-telemetry signals remain in a telemetry-health group, separate from service-impact pages. A low sample count is inconclusive; absent request or scrape data must not be interpreted as zero errors or healthy service. The 1,000-event threshold is a lab guard, not a universal production threshold. This follows the SRE Workbook's guidance to consider alert precision and the effect of low request volume when selecting SLO alerts. [Google SRE Workbook: Alerting on SLOs](https://sre.google/workbook/alerting-on-slos/)

### 4. Measure recovery from a consistent logical backup into an isolated target

Take a logical `pg_dump` using an exported snapshot every 240 seconds. Define RPO as the age of the consistent backup snapshot at the declared interruption, and define RTO as elapsed time from the declared interruption until restored data integrity and application read/write checks pass. Restore into the separate recovery target; never overwrite the source database during the drill. Replication is not a backup because it can reproduce logical corruption or deletion.

The merged drill wrote 235 orders during the 240 seconds after its snapshot, then reported those 235 absent from the restore. It matched hashes for 641 orders and 641 payments, verified a read and write, and measured 13.642 seconds RTO and 240.269 seconds RPO against 900- and 300-second targets. [PR #20](https://github.com/sdpb/ai-platform-lab/pull/20)

This implementation has no WAL archive or point-in-time recovery. A stricter RPO needs a recovery point more frequent than the 240-second logical-backup schedule, such as continuous WAL-based recovery. On AWS, Amazon RDS point-in-time recovery maps to continuous backups and restoring a database to a selected time; the restored resource still needs integrity and application checks. Backup retention, storage, restore capacity, and periodic drills add cost and operational work. The objectives should reflect business impact, and restore tests should validate data and elapsed recovery rather than backup existence alone. [AWS REL13-BP01](https://docs.aws.amazon.com/wellarchitected/latest/reliability-pillar/rel_planning_for_recovery_objective_defined_recovery.html), [AWS REL09-BP04](https://docs.aws.amazon.com/wellarchitected/latest/reliability-pillar/rel_backing_up_data_periodic_recovery_testing_data.html)

### 5. Mitigate first, communicate within ten minutes, and learn without blame

The runbook uses an incident commander, operations lead, communications lead, and scribe; asks for an initial impact update within ten minutes; and prioritizes mitigation while evidence is preserved. `make incident` provides the scripted fault-and-load harness, and the postmortem template calls for prevention actions with owners and verification conditions.

The blind-run first-update time was not measured, and a blind-run postmortem was intentionally skipped. These are not claimed as measured Week 5 outcomes. Postmortems should document impact, contributing causes, mitigations, and prevention work without assigning blame, consistent with Google's postmortem guidance. [Google SRE: Postmortem Culture](https://sre.google/sre-book/postmortem-culture/)

## Consequences and limits

- The signal stack, Prometheus history, and restore target are local lab resources. Notifications are not delivered to an external on-call system.
- Synthetic rule tests validate alert logic but not real 30-day SLO attainment. The local exercises do not prove production scale, retention, or recovery.
- Logical backups meet the measured Week 5 lab objective, but do not provide point-in-time recovery. WAL/PITR remains the primary recovery gap for a tighter RPO.
- The incident harness and response template exist; the blind first-update result and postmortem remain unmeasured by design.
