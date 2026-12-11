"""coldchain-bench-report: turn a benchmark run directory into tables, projections and a chart.

    coldchain-bench-report --run bench/out/<run id> --price-per-mb 0.0X --sim-fee 2.00

Writes REPORT.md, summary.json and chart.svg into the run directory. Three byte counts per
phase, from the inside out:
  app    TLS records this client sent and received (exact; excludes TCP/IP headers, DNS)
  iface  the cellular interface's kernel counters (all IP traffic), minus the background
         rate measured during the quiet settle periods
  sim    what Telnyx billed, from sim_usage.csv (coldchain-bench-observe), when present
The gap between them is itself a result: TCP/IP overhead (iface - app) and carrier
accounting (sim - iface).
"""

from __future__ import annotations

import argparse
import csv
import json
import math
from collections import Counter
from pathlib import Path
from statistics import median
from typing import Any

PROJECT_INTERVALS = [30, 60, 300, 900]


def pct(values: list[float], p: float) -> float | None:
    """Nearest-rank percentile, the same definition the server uses."""
    if not values:
        return None
    s = sorted(values)
    return s[max(1, math.ceil(p / 100 * len(s))) - 1]


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def load_sim(path: Path) -> list[tuple[float, int]]:
    if not path.exists():
        return []
    rows = []
    with path.open() as f:
        for r in csv.DictReader(f):
            if r.get("consumed_bytes"):
                rows.append((float(r["t"]), int(float(r["consumed_bytes"]))))
    return sorted(rows)


def iface_delta(before: dict | None, after: dict | None) -> int | None:
    if not before or not after:
        return None
    bits = after.get("counter_bits")  # Darwin's getifaddrs counters are 32-bit and wrap

    def delta(key: str) -> int:
        d = after[key] - before[key]
        return d % (1 << bits) if bits else d

    return delta("tx_bytes") + delta("rx_bytes")


def analyze(run: Path) -> dict[str, Any]:
    lines = load_jsonl(run / "phases.jsonl")
    phases = [p for p in lines if "phase" in p]
    settles = [p for p in lines if "settle_after" in p]
    reqs = load_jsonl(run / "requests.jsonl")
    env = json.loads((run / "environment.json").read_text()) if (run / "environment.json").exists() else {}
    sim = load_sim(run / "sim_usage.csv")

    # Background traffic on the interface while the benchmark was idle (OS, NTP, DNS...).
    bg_bytes = sum(iface_delta(s["iface_before"], s["iface_after"]) or 0 for s in settles)
    bg_secs = sum(s["seconds"] for s in settles if s.get("iface_before") and s.get("iface_after"))
    bg_rate = bg_bytes / bg_secs if bg_secs else None

    sim_steps = [b[1] - a[1] for a, b in zip(sim, sim[1:], strict=False) if b[1] != a[1]]
    out: dict[str, Any] = {
        "run": run.name,
        "environment": env,
        "background_bytes_per_s": None if bg_rate is None else round(bg_rate, 2),
        "sim_samples": len(sim),
        "sim_smallest_step_bytes": min((abs(s) for s in sim_steps), default=None),
        "phases": [],
    }
    settle_s = env.get("settle_s", 0) or 0
    for i, p in enumerate(phases):
        rs = [r for r in reqs if r["phase"] == p["phase"]]
        ok = [r for r in rs if r.get("status") == 200]
        errors = [r for r in rs if "error" in r or (r.get("status") and r["status"] != 200)]
        n = p["readings_captured"] or 0
        app = sum(r.get("tx_bytes", 0) + r.get("rx_bytes", 0) for r in rs)
        hs = sum(r.get("handshake_tx", 0) + r.get("handshake_rx", 0) for r in rs)
        payload = sum(r.get("body_bytes", 0) for r in rs if "tx_bytes" in r)
        resp = sum(r.get("response_body_bytes", 0) for r in rs)
        duration = p["ended_at"] - p["started_at"]
        iface = iface_delta(p.get("iface_before"), p.get("iface_after"))
        iface_net = None if iface is None else iface - (bg_rate or 0) * duration

        sim_bytes = None
        if sim:
            before = [v for t, v in sim if t <= p["started_at"]]
            next_start = phases[i + 1]["started_at"] if i + 1 < len(phases) else p["ended_at"] + settle_s
            after = [v for t, v in sim if p["ended_at"] + 0.8 * settle_s <= t <= next_start]
            if before and after:
                sim_bytes = after[-1] - before[-1]

        radio = p.get("radio", [])
        rats = Counter(r.get("rat") or "unknown" for r in radio)
        rsrp = [r["rsrp_dbm"] for r in radio if isinstance(r.get("rsrp_dbm"), int | float)]
        sinr = [r["sinr_db"] for r in radio if isinstance(r.get("sinr_db"), int | float)]
        per_req = [r["tx_bytes"] + r["rx_bytes"] for r in ok]
        rtt = [r["rtt_ms"] for r in ok]
        lag = [r["ingest_lag_ms"] for r in ok if r.get("ingest_lag_ms") is not None]
        conn = [r["connect_ms"] for r in ok if r.get("connect_ms") is not None]
        best = sim_bytes if sim_bytes is not None else iface_net if iface_net is not None else app
        out["phases"].append(
            {
                "phase": p["phase"],
                "mode": p["mode"],
                "interval_s": p["interval_s"],
                "batch": p["batch"],
                "duration_s": round(duration),
                "readings": n,
                "requests": len(rs),
                "requests_ok": len(ok),
                "errors": len(errors),
                "queue_left": p.get("queue_left", 0),
                "new_connections": sum(1 for r in ok if r.get("new_connection")),
                "tls_resumed": sum(1 for r in ok if r.get("tls_resumed")),
                "bytes": {
                    "app": app,
                    "handshake": hs,
                    "request_payload": payload,
                    "response_body": resp,
                    "framing": max(0, app - hs - payload - resp),
                    "iface": iface,
                    "iface_minus_background": None if iface_net is None else round(iface_net),
                    "sim": sim_bytes,
                },
                "bytes_per_reading": {
                    "app": round(app / n, 1) if n else None,
                    "iface": round(iface_net / n, 1) if n and iface_net is not None else None,
                    "sim": round(sim_bytes / n, 1) if n and sim_bytes is not None else None,
                    "best": round(best / n, 1) if n else None,
                    "best_source": "sim" if sim_bytes is not None else "iface" if iface_net is not None else "app",
                },
                "bytes_per_request": {"p50": pct(per_req, 50), "p95": pct(per_req, 95), "p99": pct(per_req, 99)},
                "rtt_ms": {"p50": pct(rtt, 50), "p95": pct(rtt, 95), "p99": pct(rtt, 99), "n": len(rtt)},
                "ingest_lag_ms": {"p50": pct(lag, 50), "p95": pct(lag, 95), "p99": pct(lag, 99), "n": len(lag)},
                "connect_ms_p50": pct(conn, 50),
                "radio": {
                    "rat": dict(rats),
                    "rsrp_dbm_median": median(rsrp) if rsrp else None,
                    "rsrp_dbm_min": min(rsrp) if rsrp else None,
                    "rsrp_dbm_max": max(rsrp) if rsrp else None,
                    "sinr_db_median": median(sinr) if sinr else None,
                },
            }
        )
    # Reconciliation: the SIM counter over the whole run vs the sum attributed to phases.
    # A large difference means the counter lags or steps coarsely and attribution is unreliable.
    if sim and phases:
        before_run = [v for t, v in sim if t <= phases[0]["started_at"]]
        if before_run:
            attributed = [p["bytes"]["sim"] for p in out["phases"] if p["bytes"]["sim"] is not None]
            out["sim_run_total_bytes"] = sim[-1][1] - before_run[-1]
            out["sim_attributed_to_phases_bytes"] = sum(attributed) if attributed else None
    return out


def project(bpr: float, interval_s: int, price_per_mb: float | None, sim_fee: float) -> dict[str, Any]:
    per_day = 86_400 / interval_s * bpr
    mb_month = per_day * 30 / 1_000_000
    return {
        "bytes_per_day": round(per_day),
        "mb_per_month": round(mb_month, 2),
        "usd_per_month": None if price_per_mb is None else round(mb_month * price_per_mb + sim_fee, 2),
    }


def fmt(v: Any, unit: str = "") -> str:
    if v is None:
        return "n/a"
    if isinstance(v, float):
        v = round(v, 1)
    return f"{v:,}{unit}" if isinstance(v, int | float) else str(v)


def chart(summary: dict[str, Any]) -> str:
    """Stacked bars: where each reading's bytes go (TLS level), plus the interface-level total."""
    ph = summary["phases"]
    if not ph:
        return ""
    w, row, left = 760, 34, 190
    h = 60 + row * len(ph)
    vals = []
    for p in ph:
        b, n = p["bytes"], max(1, p["readings"])
        vals.append(
            {
                "payload": b["request_payload"] / n,
                "response": b["response_body"] / n,
                "framing": b["framing"] / n,
                "handshake": b["handshake"] / n,
                "iface": (b["iface_minus_background"] / n) if b["iface_minus_background"] is not None else None,
            }
        )
    top = max(max(v["payload"] + v["response"] + v["framing"] + v["handshake"], v["iface"] or 0) for v in vals) or 1
    scale = (w - left - 40) / top
    colors = {"payload": "#5b9bd5", "response": "#8fbcdc", "framing": "#e0a43a", "handshake": "#e5534b"}
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" font-family="system-ui, sans-serif" '
        f'font-size="12"><rect width="{w}" height="{h}" fill="white"/>',
        '<text x="10" y="20" font-size="14" font-weight="600">Bytes per reading by phase (TLS level; '
        "black tick = interface level)</text>",
    ]
    for i, (p, v) in enumerate(zip(ph, vals, strict=True)):
        y = 40 + i * row
        parts.append(f'<text x="10" y="{y + 15}">{p["phase"]}</text>')
        x = left
        for k in ("payload", "response", "framing", "handshake"):
            bw = v[k] * scale
            parts.append(f'<rect x="{x:.1f}" y="{y}" width="{bw:.1f}" height="20" fill="{colors[k]}"/>')
            x += bw
        total = v["payload"] + v["response"] + v["framing"] + v["handshake"]
        parts.append(f'<text x="{x + 6:.1f}" y="{y + 15}">{total:,.0f} B</text>')
        if v["iface"] is not None:
            ix = left + v["iface"] * scale
            parts.append(
                f'<line x1="{ix:.1f}" x2="{ix:.1f}" y1="{y - 3}" y2="{y + 23}" stroke="black" stroke-width="2"/>'
            )
    lx = left
    for k, c in colors.items():
        parts.append(
            f'<rect x="{lx}" y="{h - 16}" width="10" height="10" fill="{c}"/><text x="{lx + 14}" y="{h - 7}">{k}</text>'
        )
        lx += 110
    parts.append("</svg>")
    return "\n".join(parts)


def report(summary: dict[str, Any], price_per_mb: float | None, sim_fee: float) -> str:
    env = summary["environment"]
    L = [f"# Benchmark run `{summary['run']}`", ""]
    L.append(f"- Device `{env.get('device_id')}`, agent {env.get('agent_version')}, {env.get('platform')}")
    L.append(f"- Modem: {env.get('modem', {}).get('raw') or 'n/a'}")
    clock = env.get("clock", {})
    L.append(f"- Clock: NTPSynchronized={clock.get('NTPSynchronized', 'unknown')}")
    L.append(f"- Background traffic on the interface while idle: {fmt(summary['background_bytes_per_s'], ' B/s')}")
    L.append(
        f"- SIM usage samples: {summary['sim_samples']}, smallest change seen: "
        f"{fmt(summary['sim_smallest_step_bytes'], ' B')}"
    )
    if summary.get("sim_run_total_bytes") is not None:
        L.append(
            f"- SIM billed over the whole run: {fmt(summary['sim_run_total_bytes'], ' B')}; attributed to phases: "
            f"{fmt(summary.get('sim_attributed_to_phases_bytes'), ' B')} (the difference is settle-period background "
            "and counter lag)"
        )
    if env.get("quick"):
        L.append("- **Quick dry run: phases shortened to 60 s. Not a result.**")
    L += [
        "",
        "## Bytes per reading",
        "",
        "| phase | mode | batch | readings | app (TLS) | iface (IP) | SIM billed | handshake share "
        "| per request p50 / p95 / p99 |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for p in summary["phases"]:
        b, bpr, bpq = p["bytes"], p["bytes_per_reading"], p["bytes_per_request"]
        share = f"{b['handshake'] / b['app'] * 100:.0f}%" if b["app"] else "n/a"
        L.append(
            f"| {p['phase']} | {p['mode']} | {p['batch']} | {p['readings']} | {fmt(bpr['app'], ' B')} | "
            f"{fmt(bpr['iface'], ' B')} | {fmt(bpr['sim'], ' B')} | {share} | "
            f"{fmt(bpq['p50'])} / {fmt(bpq['p95'])} / {fmt(bpq['p99'])} B |"
        )
    L += [
        "",
        "## Latency",
        "",
        "| phase | RTT p50 / p95 / p99 | capture-to-ingest p50 / p95 / p99 | connect p50 | n |",
        "|---|---|---|---|---|",
    ]
    for p in summary["phases"]:
        r, g = p["rtt_ms"], p["ingest_lag_ms"]
        L.append(
            f"| {p['phase']} | {fmt(r['p50'])} / {fmt(r['p95'])} / {fmt(r['p99'])} ms | "
            f"{fmt(g['p50'])} / {fmt(g['p95'])} / {fmt(g['p99'])} ms | {fmt(p['connect_ms_p50'], ' ms')} | {r['n']} |"
        )
    L += [
        "",
        "## Monthly data and cost per device",
        "",
        f"Using the best measured bytes per reading (SIM billed > interface > app). Price: "
        f"{'$' + str(price_per_mb) + '/MB' if price_per_mb is not None else 'not set (--price-per-mb)'}"
        f" + ${sim_fee:.2f}/month SIM fee.",
        "",
        "| phase | " + " | ".join(f"every {s}s" for s in PROJECT_INTERVALS) + " |",
        "|---|" + "---|" * len(PROJECT_INTERVALS),
    ]
    for p in summary["phases"]:
        bpr = p["bytes_per_reading"]["best"]
        if not bpr:
            continue
        cells = []
        for s in PROJECT_INTERVALS:
            pr = project(bpr, s, price_per_mb, sim_fee)
            cells.append(
                f"{pr['mb_per_month']} MB" + (f", ${pr['usd_per_month']}" if pr["usd_per_month"] is not None else "")
            )
        L.append(f"| {p['phase']} ({p['bytes_per_reading']['best_source']}) | " + " | ".join(cells) + " |")
    L += [
        "",
        "## Radio and data quality",
        "",
        "| phase | RAT | RSRP median (min..max) | SINR median | errors | new conns | TLS resumed | left in queue |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for p in summary["phases"]:
        r = p["radio"]
        L.append(
            f"| {p['phase']} | {', '.join(f'{k} x{v}' for k, v in r['rat'].items())} | "
            f"{fmt(r['rsrp_dbm_median'])} ({fmt(r['rsrp_dbm_min'])}..{fmt(r['rsrp_dbm_max'])}) dBm | "
            f"{fmt(r['sinr_db_median'])} dB | {p['errors']} | {p['new_connections']} | {p['tls_resumed']} | "
            f"{p['queue_left']} |"
        )
    L += [
        "",
        "Projections assume the per-reading cost measured at the phase's interval holds at other intervals. "
        "That is not true for keep-alive at long intervals: carrier NAT and server idle timeouts close the "
        "connection, so each report pays a new handshake (see the resume and fresh phases).",
        "",
        "![bytes per reading](chart.svg)",
        "",
    ]
    return "\n".join(L)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--run", required=True, help="run directory written by coldchain-bench")
    ap.add_argument("--price-per-mb", type=float, default=None, help="USD per MB for your SIM's zone (rate card)")
    ap.add_argument("--sim-fee", type=float, default=2.00, help="USD per active SIM per month")
    a = ap.parse_args(argv)
    run = Path(a.run)
    summary = analyze(run)
    for p in summary["phases"]:
        bpr = p["bytes_per_reading"]["best"]
        p["projection"] = {str(s): project(bpr, s, a.price_per_mb, a.sim_fee) for s in PROJECT_INTERVALS} if bpr else {}
    (run / "summary.json").write_text(json.dumps(summary, indent=2))
    (run / "chart.svg").write_text(chart(summary))
    (run / "REPORT.md").write_text(report(summary, a.price_per_mb, a.sim_fee))
    print(f"wrote {run / 'REPORT.md'}, {run / 'summary.json'}, {run / 'chart.svg'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
