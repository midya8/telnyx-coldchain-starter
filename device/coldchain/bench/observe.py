"""coldchain-bench-observe: record a SIM's billed data usage over time, from another machine.

    bws run -- coldchain-bench-observe --sim-card-id <uuid> --out bench/out/<run id>/sim_usage.csv

Runs on a laptop on Wi-Fi or Ethernet, never on the device, so the polling itself is not
part of what is being measured. Polls GET /v2/sim_cards/{id} (current_billing_period_consumed_data)
every --every seconds and appends one CSV row per poll. The analysis attributes usage to a
benchmark phase from the readings just before and just after it, once the counter has
settled; it also reports how often the counter actually changed (its update granularity).
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path

UNIT = {"B": 1, "KB": 1_000, "MB": 1_000_000, "GB": 1_000_000_000}


def fetch(sim_card_id: str, api_key: str, base: str = "https://api.telnyx.com/v2") -> dict:
    req = urllib.request.Request(f"{base}/sim_cards/{sim_card_id}", headers={"Authorization": f"Bearer {api_key}"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read())["data"]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--sim-card-id", required=True)
    ap.add_argument("--out", required=True, help="CSV file to append to")
    ap.add_argument("--every", type=float, default=60.0, help="seconds between polls")
    ap.add_argument("--duration", type=float, default=0, help="stop after this many seconds (0 = until Ctrl-C)")
    a = ap.parse_args(argv)
    api_key = os.environ.get("TELNYX_API_KEY")
    if not api_key:
        raise SystemExit("TELNYX_API_KEY is not set (e.g. run under `bws run --`)")

    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    new = not out.exists()
    start = time.time()
    with out.open("a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(
                [
                    "t",
                    "consumed_amount",
                    "consumed_unit",
                    "consumed_bytes",
                    "status",
                    "live_data_session",
                    "data_limit_amount",
                    "data_limit_unit",
                ]
            )
        while not a.duration or time.time() - start < a.duration:
            try:
                d = fetch(a.sim_card_id, api_key)
                used = d.get("current_billing_period_consumed_data") or {}
                limit = d.get("data_limit") or {}
                amount, unit = used.get("amount"), (used.get("unit") or "").upper()
                nbytes = round(float(amount) * UNIT[unit]) if amount is not None and unit in UNIT else ""
                row = [
                    round(time.time(), 3),
                    amount,
                    unit,
                    nbytes,
                    (d.get("status") or {}).get("value"),
                    d.get("live_data_session"),
                    limit.get("amount"),
                    limit.get("unit"),
                ]
                w.writerow(row)
                f.flush()
                print(
                    json.dumps({"t": row[0], "consumed": f"{amount} {unit}", "status": row[4], "session": row[5]}),
                    flush=True,
                )
            except (urllib.error.URLError, KeyError, ValueError) as e:
                print(json.dumps({"t": round(time.time(), 3), "error": str(e)[:200]}), flush=True)
            time.sleep(a.every)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
