# Week 5 Mission: SLO Alert Tests

Standalone Prometheus exercise for a checkout availability SLO. It uses only synthetic `http_requests_total` and `up` series and does not depend on OrderLab files.

## Run

```sh
docker run --rm -v "$PWD/missions/week-05:/m:ro" --entrypoint promtool prom/prometheus:v3.5.0@sha256:63805ebb8d2b3920190daf1cb14a60871b16fd38bed42b857a3182bc621f4996 check rules /m/slo_rules.yml
docker run --rm -v "$PWD/missions/week-05:/m:ro" --entrypoint promtool prom/prometheus:v3.5.0@sha256:63805ebb8d2b3920190daf1cb14a60871b16fd38bed42b857a3182bc621f4996 test rules /m/slo_rules_test.yml
```

## Scenarios and Measured Results

The availability objective is 99.9% over 30 days. The 14.4× 1h/5m and 6× 6h/30m tiers page; the 1× 3d/6h tier opens a ticket. Each tier requires at least 1,000 eligible events in its long window.

| Scenario | Input series | Expected alerts | Result |
|---|---|---|---|
| `normal-traffic-within-budget` | 1,000 `200` requests/min and a healthy `up` series for 3 days | No burn, low-traffic, or telemetry alerts | PASS |
| `sustained-failure-fires-burn-tiers` | 980 `200` and 20 `503` requests/min for 3 days | Fast and slow pages and budget-burn ticket, with asserted labels and annotations | PASS |
| `short-spike-clears-after-five-minute-window` | 3 days of normal traffic, one minute of `503`, then `200` traffic resumes | Fast page during recovery, then no fast page after the five-minute window clears | PASS |
| `low-traffic-suppresses-burn-pages` | One `200` and one `503` request/min for one hour; target stays up | Burn alerts stay empty; low-traffic info alert fires | PASS |
| `stopped-series-raise-telemetry-alert` | Request and `up` series stop after minute 5 | Telemetry-absent warning fires; burn alerts stay empty | PASS |

The minimum-event guard keeps a small sample from triggering a service-impact page. Google SRE notes that low traffic can make one failure dominate the observed error ratio, so a quiet service needs an explicit policy for insufficient signal. The low-traffic notice stays in the telemetry-health group; missing scrape data raises a separate warning. [Google SRE Workbook: Alerting on SLOs](https://sre.google/workbook/alerting-on-slos/).

`promtool` fixtures use synthetic timestamps and compact counter series, so the 30-day objective is tested without waiting in real time. The table results must come from the saved run in `evidence/week5-promtool-mission/promtool.log`.
