import argparse
import json
import os
import random
import secrets
import signal
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from lab import ROOT, Lab, request
from load import request_order, run_load
from release import wait_ready

EVIDENCE = ROOT / "evidence/week5-incident"
STATE = EVIDENCE / "active.json"
SCENARIOS = ("slow-dependency", "bad-rollout", "resource-exhaustion")
FIRST_UPDATE_TARGET_SECONDS = 600
TRAFFIC_WORKERS = 12
HEALTHY_SECONDS = 60
RECOVERED_P95_MS = 400


def now():
    return datetime.now(timezone.utc)


def seconds_since(started_at):
    return round((now() - datetime.fromisoformat(started_at)).total_seconds(), 1)


def save(state):
    STATE.write_text(json.dumps(state, indent=2) + "\n")


def load_state():
    if not STATE.exists():
        raise SystemExit("No active incident: run make incident first")
    return json.loads(STATE.read_text())


def traffic(url):
    def worker():
        while True:
            request_order(url, "incident-" + uuid.uuid4().hex, timeout=5)
            time.sleep(.2)
    threads = [threading.Thread(target=worker, daemon=True) for _ in range(TRAFFIC_WORKERS)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()


def inject(lab, scenario):
    token = lab.env["LAB_ADMIN_TOKEN"]
    if scenario == "slow-dependency":
        request(lab.stub, "/admin/faults", {"latency_ms": 450}, token, "PUT")
    elif scenario == "bad-rollout":
        env = {**os.environ, **lab.env, "APP_VERSION": "orderlab:rc-" + secrets.token_hex(3),
               "INITIAL_FAIL_EVERY": "4"}
        lab.compose("up", "-d", "--no-deps", "--force-recreate", "--pull", "never", "api", env=env)
        wait_ready(lab.url)
    else:
        request(lab.url, "/admin/faults", {"db_hold_ms": 1500}, token, "PUT")


def start(lab, scenario):
    if STATE.exists():
        raise SystemExit(f"An incident is already active: resolve it or remove {STATE}")
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    lab.reset_faults()
    process = subprocess.Popen([sys.executable, __file__, "traffic", "--url", lab.url],
                               start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print(f"Healthy traffic running ({TRAFFIC_WORKERS} clients); an incident starts within {HEALTHY_SECONDS} s.")
    time.sleep(HEALTHY_SECONDS)
    inject(lab, scenario)
    state = {"scenario": scenario, "started_at": now().isoformat(), "traffic_pid": process.pid, "updates": []}
    save(state)
    print(f"Incident started at {state['started_at']}. First status update due within "
          f"{FIRST_UPDATE_TARGET_SECONDS // 60} min: python3 scripts/incident.py update \"...\"")


def update(message):
    state = load_state()
    entry = {"at": now().isoformat(), "elapsed_seconds": seconds_since(state["started_at"]), "message": message}
    state["updates"].append(entry)
    save(state)
    print(f"Update {len(state['updates'])} logged at +{entry['elapsed_seconds']} s")


def resolve(lab):
    state = load_state()
    probe = run_load(lab.url, 200, 4, warmup=0)
    elapsed = seconds_since(state["started_at"])
    if probe["error_rate"] > 0 or probe["p95_ms"] >= RECOVERED_P95_MS:
        print(json.dumps(probe, indent=2))
        raise SystemExit(f"Not recovered at +{elapsed} s: need 0 errors and p95 < {RECOVERED_P95_MS} ms")
    try:
        os.kill(state["traffic_pid"], signal.SIGTERM)
    except ProcessLookupError:
        pass
    order = lab.seed(1)[0]
    first = state["updates"][0]["elapsed_seconds"] if state["updates"] else None
    report = {
        **state,
        "verified_recovery_seconds": elapsed,
        "first_update_seconds": first,
        "first_update_within_target": first is not None and first <= FIRST_UPDATE_TARGET_SECONDS,
        "running_version": request(lab.url, "/version")["version"],
        "probe": probe,
        "new_order_confirmed": request(lab.url, "/orders/" + order["id"])["status"] == "confirmed",
    }
    path = EVIDENCE / ("incident-" + state["started_at"][:19].replace(":", "") + ".json")
    path.write_text(json.dumps(report, indent=2) + "\n")
    STATE.unlink()
    print(json.dumps(report, indent=2))
    print(f"Saved {path.relative_to(ROOT)}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--env-file", type=Path, default=ROOT / ".env")
    commands = parser.add_subparsers(dest="command", required=True)
    begin = commands.add_parser("start")
    begin.add_argument("--scenario", choices=SCENARIOS)
    commands.add_parser("update").add_argument("message")
    commands.add_parser("resolve")
    commands.add_parser("traffic").add_argument("--url", required=True)
    args = parser.parse_args()
    if args.command == "traffic":
        return traffic(args.url)
    if args.command == "update":
        return update(args.message)
    lab = Lab(args.env_file)
    if args.command == "start":
        start(lab, args.scenario or random.choice(SCENARIOS))
    else:
        resolve(lab)


if __name__ == "__main__":
    main()
