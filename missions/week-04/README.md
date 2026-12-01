# Week 4 Mission: Idempotent Retries and Jitter Lab

Standalone exercise isolating client-side resilience against a flaky downstream stub (`missions/week-04/retries_lab.py`, Python standard library only).

## Run

```sh
python3 missions/week-04/retries_lab.py --out evidence/week4-mission
```

## Experiments and Measured Results

The command above writes raw results and the amplification chart to the local, Git-ignored `evidence/week4-mission/` directory. Attach screenshots of the significant results and chart to the mission PR; do not add generated evidence files to Git.

The values below are the saved run in `evidence/week4-mission/results.json`. Post-commit duplicate counts and retry-budget limits are invariant; jitter attempt counts and timing vary with scheduling, so use the JSON from the run shown in a screenshot when reporting those measurements.

### 1. Post-commit timeouts and idempotency (100 logical orders, 300 ms server post-commit delay > 200 ms client timeout)

| Mode | Logical orders | Orders stored | Duplicates | Succeeded | Total attempts |
|---|---:|---:|---:|---:|---:|
| Without `Idempotency-Key` | 100 | 400 | 300 | 0 | 400 |
| With `Idempotency-Key` | 100 | 100 | **0** | **100** | 200 |

- Reusing an existing `Idempotency-Key` with a different payload returns **HTTP 422** (rejected without mutating or duplicating the original order).
- On retry after a lost post-commit response, the stub detects the stored key + matching payload hash and replays the original order (`200`, `replayed: true`).

### 2. Retry amplification with and without full jitter (200 synchronized clients into a 300 ms outage, capacity 10, 20 ms service time)

| Strategy | Clients | Total attempts | Amplification | Succeeded | Backlog drain time |
|---|---:|---:|---:|---:|---:|
| Exponential backoff, no jitter | 200 | 1044 | 5.22x | 200 | 2.46 s |
| Exponential backoff, full jitter | 200 | 1122 | 5.61x | 200 | **1.49 s** |

Without jitter, all 200 clients synchronize on the same power-of-two backoff boundaries (`0.02s`, `0.04s`, `0.08s`, ...) and repeatedly hit the 10-slot concurrency cap in waves that the stub must shed with `503`. Full jitter (`random.uniform(0, delay)`) spreads arrivals across the window so the stub stays steadily utilized and drains the backlog **39% faster** (`1.49 s` vs `2.46 s`).

### 3. Bounded retries under sustained latency (100 calls, 500 ms dependency latency > 200 ms timeout)

| Policy | Logical calls | Total attempts | Amplification | Succeeded |
|---|---:|---:|---:|---:|
| Max attempts only (`attempts=3`) | 100 | 300 | 3.0x | 0 |
| Max attempts + `RetryBudget` (capacity 10, +0.1/success) | 100 | **110** | **1.1x** | 0 |

When a dependency is continuously failing/slow, per-request max-attempts still multiplies load by `3x`. A shared token-bucket retry budget caps total extra retry traffic to 10 tokens while the dependency stays unhealthy, preventing retry storms from amplifying the outage.
