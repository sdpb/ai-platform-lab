import argparse
import json
import time
from pathlib import Path

from lab import ROOT, Lab, backup, restore


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--env-file", type=Path, default=ROOT / ".env")
    parser.add_argument("--interval", type=int, default=240)
    parser.add_argument("--output", type=Path, default=ROOT / "evidence/week5-slo-dr/restore-drill.json")
    args = parser.parse_args()
    lab = Lab(args.env_file)
    lab.reset_faults()
    archive = backup(lab)
    disaster_at = time.monotonic() + args.interval
    written = 0
    while time.monotonic() < disaster_at:
        lab.seed(1)
        written += 1
        time.sleep(1)
    report = restore(lab, archive)
    assert report["new_orders_not_in_backup"] == written, (report["new_orders_not_in_backup"], written)
    result = {"backup_interval_seconds": args.interval, "orders_written_after_backup": written, **report}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result, indent=2))
    if not report["targets_met"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
