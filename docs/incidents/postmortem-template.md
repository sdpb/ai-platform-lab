# Postmortem: <title>

| Field | Value |
|---|---|
| Date | YYYY-MM-DD |
| Authors | |
| Status | Draft / Reviewed / Actions complete |
| Severity | |
| Incident start | HH:MM:SS UTC |
| First status update | HH:MM:SS UTC (+N min, target ≤ 10 min) |
| Mitigated | HH:MM:SS UTC |
| Verified recovery | HH:MM:SS UTC (+N min) |
| Evidence | `evidence/<week>/incident-<start>.json`, trace ids, dashboard screenshots |

This review is blameless. It describes what the system and the process allowed, not who made a mistake.

## Summary

Two or three sentences: what users saw, for how long, and what stopped it.

## Impact

- Requests affected, error ratio and p95 at worst, from Prometheus
- Error budget consumed, from `orders:availability_errors:ratio_rate*`
- Data correctness: confirmed, how

## Detection

Which alert or observation first showed the problem, when, and how long after the start. If an alert should have fired earlier or did not fire, say which.

## Timeline

| Time (UTC) | Elapsed | Event |
|---|---|---|
| | +0:00 | Impact starts |
| | | First alert or observation |
| | | First status update |
| | | Hypothesis tested, with result |
| | | Mitigation applied |
| | | Recovery verified |

## Root cause and contributing conditions

The trigger, then the conditions that turned it into user impact: missing limits, retry policy, rollout gates, alert gaps.

## What went well

## What was difficult

## Prevention actions

At least three. Each action must change the system or the process, not ask people to be more careful.

| Action | Type | Owner | Due | Verified when |
|---|---|---|---|---|
| | Prevent / Detect / Mitigate | | | |
| | | | | |
| | | | | |

## Decisions

Link the ADR when an action changes the design.
