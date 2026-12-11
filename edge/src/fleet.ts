// Fleet-level signals beyond logs: readings/min, duplicate rate, ingest lag
// percentiles and per-device staleness, aggregated on read from each Device actor.
//
// This fan-out is fine for tens of devices. At thousands, aggregate on write instead
// (sharded counter actors keyed by hash(device_id) % N) or export the structured
// ingest logs over OTLP (`telnyx-edge log-export set`) to a metrics backend.

import { percentiles } from "./core/stats.js";
import type { DeviceStats } from "./core/device-state.js";

export interface FleetRow extends Partial<DeviceStats> {
  device_id: string;
  label?: string;
  sim_card_id?: string;
  error?: string;
}

export async function mapLimit<T, R>(items: T[], limit: number, fn: (t: T) => Promise<R>): Promise<R[]> {
  const out = new Array<R>(items.length);
  let next = 0;
  const workers = Array.from({ length: Math.min(limit, items.length) }, async () => {
    while (next < items.length) {
      const i = next++;
      out[i] = await fn(items[i]!);
    }
  });
  await Promise.all(workers);
  return out;
}

export function aggregate(rows: FleetRow[], now: number) {
  const ok = rows.filter((r) => !r.error && r.last_1m);
  const sum = (pick: (r: FleetRow) => number) => ok.reduce((a, r) => a + pick(r), 0);
  const acc1 = sum((r) => r.last_1m!.accepted + r.last_1m!.late);
  const acc15 = sum((r) => r.last_15m!.accepted + r.last_15m!.late);
  const dup15 = sum((r) => r.last_15m!.duplicate);
  const rej15 = sum((r) => r.last_15m!.rejected);
  const auth15 = sum((r) => r.last_15m!.auth_failures);
  const lag = ok.flatMap((r) => r.lag_samples ?? []);
  const byAlert: Record<string, number> = {};
  const byConn: Record<string, number> = {};
  for (const r of ok) {
    byAlert[r.alert ?? "unknown"] = (byAlert[r.alert ?? "unknown"] ?? 0) + 1;
    byConn[r.connectivity ?? "unknown"] = (byConn[r.connectivity ?? "unknown"] ?? 0) + 1;
  }
  return {
    generated_at: now,
    devices: rows.length,
    by_alert: byAlert,
    by_connectivity: byConn,
    readings_per_min: { last_1m: acc1, avg_15m: Number((acc15 / 15).toFixed(2)) },
    duplicate_rate_15m: acc15 + dup15 ? Number((dup15 / (acc15 + dup15)).toFixed(4)) : null,
    rejected_readings_15m: rej15,
    auth_failures_15m: auth15,
    ingest_lag_ms: { ...percentiles(lag, [50, 95, 99]), samples: lag.length },
    stalest: ok
      .filter((r) => r.age_s !== null && r.age_s !== undefined)
      .sort((a, b) => (b.age_s ?? 0) - (a.age_s ?? 0))
      .slice(0, 5)
      .map((r) => ({ device_id: r.device_id, age_s: r.age_s })),
  };
}

const esc = (s: string) => s.replace(/\\/g, "\\\\").replace(/"/g, '\\"').replace(/\n/g, "\\n");

/** Prometheus text exposition, so any scraper can graph the fleet. */
export function prometheus(rows: FleetRow[], now: number): string {
  const lines: string[] = [];
  const metric = (name: string, help: string, type: "gauge" | "counter") => {
    lines.push(`# HELP ${name} ${help}`, `# TYPE ${name} ${type}`);
  };
  const ok = rows.filter((r) => !r.error && r.totals);

  metric("coldchain_readings_total", "Readings processed per device, by outcome.", "counter");
  for (const r of ok)
    for (const [status, n] of Object.entries(r.totals!))
      if (["accepted", "late", "duplicate", "stale", "rejected"].includes(status))
        lines.push(`coldchain_readings_total{device="${esc(r.device_id)}",status="${status}"} ${n}`);

  metric("coldchain_auth_failures_total", "Rejected requests claiming this device id.", "counter");
  for (const r of ok) lines.push(`coldchain_auth_failures_total{device="${esc(r.device_id)}"} ${r.totals!.auth_failures}`);

  metric("coldchain_device_last_post_age_seconds", "Seconds since the device's last authenticated POST.", "gauge");
  for (const r of ok) if (r.age_s !== null && r.age_s !== undefined) lines.push(`coldchain_device_last_post_age_seconds{device="${esc(r.device_id)}"} ${r.age_s}`);

  metric("coldchain_device_temperature_celsius", "Latest probe temperature.", "gauge");
  for (const r of ok) if (typeof r.latest?.temp_c === "number") lines.push(`coldchain_device_temperature_celsius{device="${esc(r.device_id)}"} ${r.latest.temp_c}`);

  metric("coldchain_device_rsrp_dbm", "Latest LTE RSRP reported by the modem.", "gauge");
  for (const r of ok) if (typeof r.latest?.rsrp_dbm === "number") lines.push(`coldchain_device_rsrp_dbm{device="${esc(r.device_id)}"} ${r.latest.rsrp_dbm}`);

  metric("coldchain_device_queue_depth", "Readings queued on the device at its last POST.", "gauge");
  for (const r of ok) if (typeof r.queue_depth === "number") lines.push(`coldchain_device_queue_depth{device="${esc(r.device_id)}"} ${r.queue_depth}`);

  metric("coldchain_device_alert", "1 for the device's current alert state.", "gauge");
  for (const r of ok) lines.push(`coldchain_device_alert{device="${esc(r.device_id)}",state="${r.alert}"} 1`);

  metric("coldchain_device_online", "1 if the device posted within its offline threshold.", "gauge");
  for (const r of ok) lines.push(`coldchain_device_online{device="${esc(r.device_id)}"} ${r.connectivity === "online" ? 1 : 0}`);

  metric("coldchain_device_seq_gaps_open", "Readings below the highest seq that have not arrived yet.", "gauge");
  for (const r of ok) lines.push(`coldchain_device_seq_gaps_open{device="${esc(r.device_id)}"} ${r.seq?.gaps_open ?? 0}`);

  const lag = percentiles(ok.flatMap((r) => r.lag_samples ?? []), [50, 95, 99]);
  metric("coldchain_ingest_lag_ms", "Server receive time minus device capture time, recent readings, all devices.", "gauge");
  for (const [p, v] of Object.entries(lag)) if (v !== null) lines.push(`coldchain_ingest_lag_ms{quantile="0.${p.slice(1)}"} ${v}`);

  lines.push(`# generated_at ${now}`);
  return lines.join("\n") + "\n";
}
