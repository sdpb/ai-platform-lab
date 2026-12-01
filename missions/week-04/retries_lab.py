"""Idempotent retries lab: a flaky stub, a careful client, three experiments. Standard library only.

    python3 missions/week-04/retries_lab.py [--out evidence/week4-mission]

Exits non-zero if any acceptance check fails: 0 duplicates across 100 post-commit timeouts,
same key + different payload rejected, retries bounded under injected latency.
"""
import argparse
import concurrent.futures
import hashlib
import json
import random
import threading
import time
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


class Stub:
    """Order service with injectable faults. Orders and idempotency keys commit atomically under one lock."""

    def __init__(self):
        self.lock = threading.Lock()
        self.orders = {}       # order id -> payload
        self.keys = {}         # idempotency key -> (payload hash, order id)
        self.arrivals = []     # seconds since reset, one per request
        self.capacity = None   # max concurrent requests; excess gets 503 at once
        self.inflight = 0
        self.service_ms = 0
        self.latency_ms = 0        # before doing anything (slow dependency)
        self.post_commit_ms = 0    # after committing a NEW order (reply lost after commit)
        self.outage_ms = 0         # everything fails fast for this long after reset (a blip)
        self.t0 = time.monotonic()

    def reset(self, **faults):
        with self.lock:
            self.__init__()
            for name, value in faults.items():
                setattr(self, name, value)

    def handle(self, key, body):
        with self.lock:
            now = time.monotonic() - self.t0
            self.arrivals.append(now)
            if now * 1000 < self.outage_ms:
                return 503, {"error": "unavailable"}
            if self.capacity is not None and self.inflight >= self.capacity:
                return 503, {"error": "overloaded"}
            self.inflight += 1
        try:
            time.sleep((self.latency_ms + self.service_ms) / 1000)
            digest = hashlib.sha256(body).hexdigest()
            with self.lock:
                if key and key in self.keys:
                    stored_digest, order_id = self.keys[key]
                    if stored_digest != digest:
                        return 422, {"error": "Idempotency-Key reused with a different payload"}
                    return 200, {"id": order_id, "replayed": True}
                order_id = str(uuid.uuid4())
                self.orders[order_id] = body  # the order and its key are recorded together
                if key:
                    self.keys[key] = (digest, order_id)
            time.sleep(self.post_commit_ms / 1000)  # the caller may time out here: the order already exists
            return 201, {"id": order_id, "replayed": False}
        finally:
            with self.lock:
                self.inflight -= 1


STUB = Stub()


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 1024  # the default backlog of 5 would drop a 200-client burst in the kernel


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        try:
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            status, payload = STUB.handle(self.headers.get("Idempotency-Key"), body)
            data = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass  # the client already gave up

    def log_message(self, *args):
        pass


class RetryBudget:
    """Token bucket: each retry spends a token, each success earns back a tenth of one.
    When the bucket is empty, the client fails fast instead of adding load to a sick dependency."""

    def __init__(self, capacity=10, refill=0.1):
        self.capacity, self.refill, self.tokens = capacity, refill, capacity
        self.lock = threading.Lock()

    def spend(self):
        with self.lock:
            if self.tokens >= 1:
                self.tokens -= 1
                return True
            return False

    def earn(self):
        with self.lock:
            self.tokens = min(self.capacity, self.tokens + self.refill)


def create_order(url, payload, key=None, timeout=0.2, attempts=4, base=0.01, cap=1.0, jitter=True, budget=None):
    """One logical call. The key is chosen once and reused on every retry. Retries only what is safe:
    timeouts, connection errors and 5xx/429. 4xx is the caller's bug and is never retried."""
    body = json.dumps(payload).encode()
    headers = {"Content-Type": "application/json", **({"Idempotency-Key": key} if key else {})}
    tries = 0
    for attempt in range(attempts):
        tries += 1
        try:
            req = urllib.request.Request(url, data=body, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=timeout) as response:
                if budget:
                    budget.earn()
                return {"status": response.status, "tries": tries, **json.loads(response.read())}
        except urllib.error.HTTPError as exc:
            if exc.code < 500 and exc.code != 429:
                return {"status": exc.code, "tries": tries}
        except (TimeoutError, OSError):
            pass
        if attempt + 1 == attempts or (budget and not budget.spend()):
            break
        delay = min(cap, base * 2 ** attempt)  # capped exponential backoff
        time.sleep(random.uniform(0, delay) if jitter else delay)  # "full jitter" spreads synchronized clients
    return {"status": "failed", "tries": tries}


def parallel(fn, n, workers=100):
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(fn, range(n)))


def post_commit_timeouts(url):
    """100 orders whose first reply is lost after commit (server sleeps 300 ms > 200 ms client timeout)."""
    out = {}
    for label, with_key in (("with_idempotency_key", True), ("without_key", False)):
        STUB.reset(post_commit_ms=300)
        results = parallel(lambda i: create_order(
            url, {"customer": f"c{i}", "sku": "widget", "qty": 1},
            key=uuid.uuid4().hex if with_key else None, attempts=4), 100, workers=20)
        out[label] = {"logical_orders": 100, "orders_stored": len(STUB.orders),
                      "duplicates": len(STUB.orders) - 100,
                      "succeeded": sum(r["status"] in (200, 201) for r in results),
                      "attempts": sum(r["tries"] for r in results)}
    STUB.reset()
    key = uuid.uuid4().hex
    first = create_order(url, {"sku": "widget", "qty": 1}, key=key)
    conflict = create_order(url, {"sku": "widget", "qty": 2}, key=key)
    out["same_key_different_payload_status"] = conflict["status"]
    out["same_key_first_status"] = first["status"]
    return out


def amplification(url):
    """200 clients fire at once into a 300 ms blip; afterwards the stub serves 10 at a time (20 ms each)."""
    out = {}
    for label, jitter in (("no_jitter", False), ("full_jitter", True)):
        STUB.reset(capacity=10, service_ms=20, outage_ms=300)
        barrier = threading.Barrier(200)  # every client fires at the same instant, like after a blip

        def client(i):
            barrier.wait()
            return create_order(url, {"i": i}, key=uuid.uuid4().hex, timeout=2, attempts=10,
                                base=0.02, cap=1.0, jitter=jitter)
        start = time.monotonic()
        results = parallel(client, 200, workers=200)
        out[label] = {"clients": 200, "attempts": len(STUB.arrivals),
                      "amplification": round(len(STUB.arrivals) / 200, 2),
                      "succeeded": sum(r["status"] in (200, 201) for r in results),
                      "completion_s": round(time.monotonic() - start, 2),
                      "arrivals": sorted(STUB.arrivals)}
    return out


def bounded_under_latency(url):
    """Dependency gets slow (500 ms) with a 200 ms client timeout: every attempt times out."""
    out = {}
    for label, budget in (("max_attempts_only", None), ("with_retry_budget", RetryBudget(capacity=10))):
        STUB.reset(latency_ms=500)
        results = parallel(lambda i: create_order(url, {"i": i}, key=uuid.uuid4().hex, attempts=3,
                                                  budget=budget), 100, workers=20)
        attempts = sum(r["tries"] for r in results)
        out[label] = {"logical_calls": 100, "attempts": attempts, "amplification": round(attempts / 100, 2),
                      "succeeded": sum(r["status"] in (200, 201) for r in results)}
    return out


def svg_chart(series, bucket=0.05):
    """Attempts per 50 ms at the stub, one polyline per series. Plain SVG, no plotting library."""
    colors = {"no_jitter": "#d1495b", "full_jitter": "#2e86ab"}
    end = max(max(s) for s in series.values())
    n = int(end / bucket) + 1
    counts = {k: [0] * n for k in series}
    for k, arrivals in series.items():
        for t in arrivals:
            counts[k][int(t / bucket)] += 1
    peak = max(max(c) for c in counts.values())
    w, h, pad = 720, 300, 40
    x = lambda i: pad + i * (w - 2 * pad) / max(n - 1, 1)  # noqa: E731
    y = lambda v: h - pad - v * (h - 2 * pad) / peak  # noqa: E731
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" font-family="sans-serif" font-size="12">',
             f'<rect width="{w}" height="{h}" fill="white"/>',
             f'<line x1="{pad}" y1="{h - pad}" x2="{w - pad}" y2="{h - pad}" stroke="#888"/>',
             f'<line x1="{pad}" y1="{pad}" x2="{pad}" y2="{h - pad}" stroke="#888"/>',
             f'<text x="{pad}" y="{pad - 12}">attempts per 50 ms at the stub (peak {peak})</text>',
             f'<text x="{w - pad}" y="{h - 12}" text-anchor="end">time since burst: {end:.1f} s</text>']
    for i, (k, c) in enumerate(counts.items()):
        points = " ".join(f"{x(j):.1f},{y(v):.1f}" for j, v in enumerate(c))
        parts.append(f'<polyline fill="none" stroke="{colors[k]}" stroke-width="1.5" points="{points}"/>')
        parts.append(f'<text x="{w - pad}" y="{pad + 16 * i}" text-anchor="end" fill="{colors[k]}">{k}</text>')
    return "\n".join(parts + ["</svg>"]) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=Path("evidence/week4-mission"))
    args = parser.parse_args()
    server = Server(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/orders"

    report = {"post_commit_timeouts": post_commit_timeouts(url),
              "amplification": amplification(url),
              "bounded_under_latency": bounded_under_latency(url)}
    server.shutdown()

    args.out.mkdir(parents=True, exist_ok=True)
    amp = report["amplification"]
    (args.out / "amplification.svg").write_text(svg_chart({k: v["arrivals"] for k, v in amp.items()}))
    for v in amp.values():
        v.pop("arrivals")
    pc, bl = report["post_commit_timeouts"], report["bounded_under_latency"]
    checks = {
        "0 duplicates across 100 post-commit timeouts": pc["with_idempotency_key"]["duplicates"] == 0
        and pc["with_idempotency_key"]["succeeded"] == 100,
        "same key + different payload is rejected (422)": pc["same_key_different_payload_status"] == 422,
        "retries bounded by max attempts (<= 3x)": bl["max_attempts_only"]["attempts"] <= 300,
        "retry budget caps amplification (<= 100 calls + 10 tokens)": bl["with_retry_budget"]["attempts"] <= 110,
        # Synchronized retries arrive in waves the stub must shed; jitter turns them into a steady stream.
        "full jitter drains the backlog faster than no jitter":
            amp["full_jitter"]["completion_s"] < amp["no_jitter"]["completion_s"],
    }
    report["checks"] = checks
    (args.out / "results.json").write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report, indent=2))
    raise SystemExit(0 if all(checks.values()) else 1)


if __name__ == "__main__":
    main()
