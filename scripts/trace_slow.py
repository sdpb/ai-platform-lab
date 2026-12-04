import argparse
import json
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

from lab import ROOT, Lab, poll, request

HISTOGRAM = 'orderlab_request_duration_seconds_bucket{service="orders-api",route="/orders"}'


def slow_order(lab, latency_ms):
    token = lab.env["LAB_ADMIN_TOKEN"]
    request(lab.url, "/admin/faults", {"latency_ms": latency_ms}, token, "PUT")
    try:
        req = urllib.request.Request(lab.url + "/orders", headers={
            "Content-Type": "application/json", "Idempotency-Key": "trace-slow-" + uuid.uuid4().hex,
        }, data=json.dumps({"customer_id": "trace-slow", "sku": "slow-widget", "quantity": 1,
                            "unit_price_cents": 100}).encode())
        start = time.perf_counter()
        with urllib.request.urlopen(req, timeout=10) as response:
            order = json.loads(response.read())
            return order, response.headers["X-Trace-ID"], time.perf_counter() - start
    finally:
        lab.reset_faults()


def exemplar(lab, trace_id, since):
    query = urllib.parse.urlencode({"query": HISTOGRAM, "start": since, "end": time.time() + 60})
    prom = "http://localhost:" + lab.env.get("PROMETHEUS_PORT", "9090")
    for series in request(prom, "/api/v1/query_exemplars?" + query)["data"]:
        for found in series["exemplars"]:
            if found["labels"].get("trace_id") == trace_id:
                return {"le": series["seriesLabels"]["le"],
                        "status_class": series["seriesLabels"]["status_class"],
                        "seconds": float(found["value"])}
    return None


def log_lines(lab, trace_id, logql, since):
    query = urllib.parse.urlencode({"query": logql, "start": int(since * 1e9), "limit": 20})
    streams = lab.grafana("/api/datasources/proxy/uid/loki/loki/api/v1/query_range?" + query)["data"]["result"]
    lines = [json.loads(line) for stream in streams for _, line in stream["values"]]
    return [line for line in lines if line.get("trace_id") == trace_id] or None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--env-file", type=Path, default=ROOT / ".env")
    parser.add_argument("--latency-ms", type=int, default=800)
    parser.add_argument("--output", type=Path,
                        default=ROOT / "evidence/week5-otel-correlation/trace-slow.json")
    args = parser.parse_args()
    lab = Lab(args.env_file)
    since = time.time() - 5
    order, trace_id, elapsed = slow_order(lab, args.latency_ms)
    logql = '{service_name="orders-api"} | trace_id="' + trace_id + '"'
    services = poll(lambda: {"orders-api", "payments-stub"} <= set(lab.trace_services(trace_id)),
                    seconds=60) and lab.trace_services(trace_id)
    logs = poll(lambda: log_lines(lab, trace_id, logql, since), seconds=60)
    bucket = poll(lambda: exemplar(lab, trace_id, since), seconds=60)
    assert bucket["seconds"] >= args.latency_ms / 1000
    result = {
        "order_id": order["id"], "trace_id": trace_id, "client_seconds": round(elapsed, 3),
        "trace_services": services,
        "log_events": [line["event"] for line in logs],
        "log_span_ids": sorted({line["span_id"] for line in logs}),
        "exemplar": bucket,
        "queries": {
            "traceql": '{ trace:id = "' + trace_id + '" }',
            "logql": logql,
            "promql": "histogram_quantile(0.95, sum by (le) (rate(" + HISTOGRAM + "[5m])))",
        },
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
