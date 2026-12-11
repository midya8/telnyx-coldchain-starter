"""The report's arithmetic: background subtraction, SIM attribution, projections."""

import json

from coldchain.bench.analyze import analyze, chart, pct, project, report


def write_run(tmp_path, sim_rows):
    run = tmp_path / "run"
    run.mkdir()
    (run / "environment.json").write_text(json.dumps({"device_id": "d", "settle_s": 100, "modem": {}}))
    phases = [
        {
            "phase": "fresh",
            "mode": "fresh",
            "interval_s": 10,
            "batch": 1,
            "started_at": 1000.0,
            "ended_at": 1100.0,
            "readings_captured": 10,
            "queue_left": 0,
            "iface_before": {"tx_bytes": 0, "rx_bytes": 0, "tx_packets": 0, "rx_packets": 0},
            "iface_after": {"tx_bytes": 40_000, "rx_bytes": 30_000, "tx_packets": 0, "rx_packets": 0},
            "radio": [{"rat": "LTE-M", "rsrp_dbm": -100, "sinr_db": 5}] * 10,
        },
        # 100 s of silence carrying 1,000 bytes of background traffic -> 10 B/s
        {
            "settle_after": "fresh",
            "seconds": 100,
            "iface_before": {"tx_bytes": 40_000, "rx_bytes": 30_000},
            "iface_after": {"tx_bytes": 40_600, "rx_bytes": 30_400},
        },
        {
            "phase": "keepalive",
            "mode": "keepalive",
            "interval_s": 10,
            "batch": 1,
            "started_at": 1200.0,
            "ended_at": 1300.0,
            "readings_captured": 10,
            "queue_left": 0,
            "iface_before": {"tx_bytes": 40_600, "rx_bytes": 30_400},
            "iface_after": {"tx_bytes": 50_600, "rx_bytes": 35_400},
            "radio": [{"rat": "LTE-M", "rsrp_dbm": -98}] * 10,
        },
    ]
    (run / "phases.jsonl").write_text("\n".join(json.dumps(p) for p in phases) + "\n")
    reqs = []
    for i in range(10):
        reqs.append(
            {
                "phase": "fresh",
                "status": 200,
                "readings": 1,
                "body_bytes": 150,
                "tx_bytes": 2500,
                "rx_bytes": 3500,
                "handshake_tx": 2000,
                "handshake_rx": 3000,
                "response_body_bytes": 100,
                "new_connection": True,
                "tls_resumed": False,
                "connect_ms": 300,
                "rtt_ms": 200 + i,
                "ingest_lag_ms": 400 + i,
            }
        )
        reqs.append(
            {
                "phase": "keepalive",
                "status": 200,
                "readings": 1,
                "body_bytes": 150,
                "tx_bytes": 400,
                "rx_bytes": 300,
                "handshake_tx": 2000 if i == 0 else 0,
                "handshake_rx": 3000 if i == 0 else 0,
                "response_body_bytes": 100,
                "new_connection": i == 0,
                "tls_resumed": False if i == 0 else None,
                "connect_ms": 300 if i == 0 else None,
                "rtt_ms": 150,
                "ingest_lag_ms": 300,
            }
        )
    (run / "requests.jsonl").write_text("\n".join(json.dumps(r) for r in reqs) + "\n")
    if sim_rows:
        lines = [
            "t,consumed_amount,consumed_unit,consumed_bytes,status,live_data_session,data_limit_amount,data_limit_unit"
        ]
        lines += [f"{t},{b / 1e6},MB,{b},enabled,connected,50,MB" for t, b in sim_rows]
        (run / "sim_usage.csv").write_text("\n".join(lines) + "\n")
    return run


def test_three_views_of_the_same_bytes(tmp_path):
    run = write_run(tmp_path, [(990, 1_000_000), (1190, 1_075_000), (1395, 1_085_000)])
    s = analyze(run)
    assert s["background_bytes_per_s"] == 10.0
    fresh, keep = s["phases"]
    assert fresh["bytes"]["app"] == 60_000 and fresh["bytes_per_reading"]["app"] == 6000
    assert fresh["bytes"]["handshake"] == 50_000
    # interface bytes minus 100 s x 10 B/s of background
    assert fresh["bytes"]["iface_minus_background"] == 69_000
    assert fresh["bytes_per_reading"]["sim"] == 7500 and fresh["bytes_per_reading"]["best_source"] == "sim"
    assert keep["new_connections"] == 1 and keep["bytes_per_reading"]["app"] == 700
    assert s["sim_smallest_step_bytes"] == 10_000
    # 75,000 B (fresh) + 10,000 B (keepalive) attributed; nothing billed outside the phases here.
    assert keep["bytes"]["sim"] == 10_000
    assert s["sim_run_total_bytes"] == 85_000 and s["sim_attributed_to_phases_bytes"] == 85_000


def test_without_sim_data_the_best_source_is_the_interface(tmp_path):
    s = analyze(write_run(tmp_path, []))
    assert s["phases"][0]["bytes_per_reading"]["best_source"] == "iface"


def test_projection_and_rendering(tmp_path):
    p = project(1000, 60, price_per_mb=0.1, sim_fee=2.0)
    assert p == {"bytes_per_day": 1_440_000, "mb_per_month": 43.2, "usd_per_month": 6.32}
    s = analyze(write_run(tmp_path, []))
    md = report(s, None, 2.0)
    assert "| fresh | fresh | 1 | 10 |" in md and "not set" in md
    assert chart(s).startswith("<svg")


def test_percentiles_are_nearest_rank():
    assert pct([1, 2, 3, 4], 50) == 2 and pct([1, 2, 3, 4], 99) == 4 and pct([], 50) is None
