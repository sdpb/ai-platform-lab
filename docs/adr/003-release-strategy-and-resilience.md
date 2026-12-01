# ADR-003 — Release strategy and resilience

Status: accepted (Week 4)

## Context

A bad application release must stop before it reaches the full fleet. A schema change must allow old and new API versions to coexist while the database is expanded and backfilled. Retries after a lost response must not repeat an order's business effect. The release workflow runs on the same local kind cluster as the runtime and capacity exercises.

## Decisions

### 1. Gate releases with live traffic

`scripts/rollout-gate.sh` first measures a 30-second baseline with an in-cluster k6 pod. It requires at least 500 requests and no more than 1% errors. It then sends constant traffic while the deploy runs. The candidate fails if the error rate reaches 1% or p95 exceeds 1.2 times the baseline. The default release window is 150 seconds.

On a Kubernetes Deployment, the gate uses `kubectl rollout undo`. On an Argo Rollout, it aborts the candidate and uses `kubectl argo rollouts undo`. It waits for the previous version to become healthy and reports the halt time. The first Argo Rollout deployment has no Argo stable revision to compare, so the pipeline installs it without the shell gate; subsequent updates use both the shell gate and the Argo analysis.

Measured shell-gate runs: the healthy rollout passed with 3,001 requests, 0% errors, and p95 11.45 ms. The injected bad rollout produced 1.67% errors and was rolled back in 39 seconds. Screenshots of the local runs are attached to the PR; generated evidence remains outside Git.

### 2. Compare canary and stable replicas with Argo Rollouts

The API workload is an Argo `Rollout`, and the HPA targets its `/scale` subresource. Controller and CLI are pinned to [v1.10.2](https://github.com/argoproj/argo-rollouts/releases/tag/v1.10.2). A small in-cluster Prometheus scrapes API metrics and labels each series with `rollouts-pod-template-hash`.

The rollout exposes the latest ReplicaSet at a 50% replica ratio, waits 30 seconds, runs `api-canary-sli`, then promotes to 100% if analysis succeeds. Analysis passes stable and latest pod-template hashes as template arguments and compares only those two ReplicaSets:

- Error ratio: abort when non-2xx canary responses are at least 1% of all canary requests.
- Latency: abort when canary p95 exceeds 1.2 times stable p95.

Each metric runs twice at 30-second intervals after a 60-second initial delay. Combined with the 30-second canary pause, this gives a 60-second slow-start candidate time to become measurable before the first result. A metric failure aborts the canary and Argo keeps the stable revision serving. The 50% and 100% steps use replica ratios because no ingress traffic router is installed; the actual request split is approximate when the total replica count is odd.

The HPA controls total replicas between two and six at a 70% CPU target. Argo allocates that total between stable and canary while a rollout is in progress. The capacity sweep reached six replicas at 150 req/s; p95 improved from 98.62 ms with 62 dropped iterations at two fixed replicas to 6.75 ms with none.

The `k8s-argo-canary-test` drill sends live k6 traffic and verifies healthy promotion, an error-rate abort, and a latency abort, then restores the stable revision. Screenshots should show rollout status, the AnalysisRun measurements, and HPA target/replica count. Analysis and Prometheus data are local to the kind cluster and retained for 24 hours only.

**Alternatives considered:** an ingress traffic router would provide exact request percentages, but adds another controller to this small lab. Replica-ratio splitting is enough to teach progressive delivery and has an explicit odd-replica limitation. A single historical baseline would not compare the exact versions serving during the canary; the AnalysisTemplate instead uses each rollout's stable and latest pod hashes.

### 3. Expand and backfill the orders schema

The orders table gains an additive `currency` column. The API accepts an optional currency and uses `SCHEMA_CONTRACT=v1|v2` to model old and new application versions.

| Migration | Change |
|---|---|
| `002_expand.sql` | Add nullable `currency TEXT`. |
| `003_backfill.sql` | Repeatably set old NULL values to `USD`. |
| Future contract | Set `NOT NULL` only after old pods are gone and a NULL-count check passes. |

The v1 contract does not read or write `currency`, so it remains compatible with the expanded schema. The v2 contract writes currency and normalizes a NULL value to USD on reads. Rehearsal deployed v2, wrote an EUR order, rolled back to v1, read the EUR order, wrote a v1 order, then returned to v2 and read the v1 order as USD. The repeatable backfill left zero NULL currency values.

**Alternative considered:** add `currency` with a default and `NOT NULL` in one step. The staged migration keeps the schema change additive and lets both application contracts run during the release.

### 4. Bound retries and make order creation idempotent

The orders API stores an idempotency key and request hash with each order. A retry after a post-commit timeout returns the original result; reusing a key with a different request is rejected. The independent mission compares exponential backoff with and without full jitter and caps retries with a token budget.

Results: keyed retries stored 100 orders with zero duplicates across 100 forced post-commit timeouts; unkeyed requests stored 400 rows for 100 logical orders. Full jitter drained the 200-client backlog in 1.49 seconds versus 2.46 seconds without jitter, while increasing attempt amplification from 5.22× to 5.61×. A retry budget reduced amplification from 3.0× to 1.1× under sustained latency.

## Consequences

- Rollout aborts protect availability and latency, while schema compatibility tests protect data behavior; neither check replaces the other.
- Canary analysis needs traffic and valid metrics for both ReplicaSets. The release gate and canary drill supply k6 traffic, and the analysis fails closed if measurements error.
- Prometheus uses an emptyDir and short retention for this lab; cluster recreation clears the analysis history.
- The future contract migration remains deferred until all v1 pods are gone and backfill verification reports zero NULL rows.
- Generated logs, JSON results, and charts stay ignored by Git. Attach screenshots from outside the repository to the relevant PRs.
