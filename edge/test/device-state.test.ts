import { describe, expect, it } from "vitest";
import { DEFAULT_ALERT_CONFIG } from "../src/core/alerts.js";
import {
  applyBatch,
  markOfflineIfQuiet,
  newDeviceState,
  noteRejection,
  queueCommand,
  view,
} from "../src/core/device-state.js";
import type { IngestBatch, Reading } from "../src/core/types.js";
import { assertCodecSafe } from "./fake-runtime.js";

const T0 = 1_764_700_000_000;
const r = (seq: number, temp: number | null = 4.5, ts = T0 + seq * 30_000): Reading => ({
  seq,
  ts,
  temp_c: temp,
  rsrp_dbm: -97,
});
const batch = (readings: Reading[], over: Partial<IngestBatch> = {}): IngestBatch => ({
  device_id: "cc-fridge-01",
  kid: "1.1",
  seq_epoch: 7,
  sent_at: T0,
  received_at: T0 + 500,
  readings,
  rejected: [],
  config: DEFAULT_ALERT_CONFIG,
  ...over,
});

describe("Device state: messy delivery", () => {
  it("acknowledges a retried batch as duplicates without double counting", () => {
    const s = newDeviceState("cc-fridge-01", 7);
    expect(applyBatch(s, batch([r(1), r(2)])).counts).toMatchObject({ accepted: 2, duplicate: 0 });
    const again = applyBatch(s, batch([r(1), r(2)]));
    expect(again.counts).toMatchObject({ accepted: 0, duplicate: 2 });
    expect(s.totals).toMatchObject({ accepted: 2, duplicate: 2, requests: 2 });
    expect(s.window).toHaveLength(2);
  });

  it("accepts out-of-order readings as late, in seq order, without touching the latest reading", () => {
    const s = newDeviceState("cc-fridge-01", 7);
    applyBatch(s, batch([r(1)]));
    applyBatch(s, batch([r(4, 5.5)]));
    const out = applyBatch(s, batch([r(3, 9), r(2, 9)]));
    expect(out.results.map((x) => [x.seq, x.status])).toEqual([
      [2, "late"],
      [3, "late"],
    ]);
    expect(s.latest!.seq).toBe(4);
    expect(s.window.map((w) => w.seq)).toEqual([1, 2, 3, 4]);
    // Late readings never drive the alert: two late 9 C readings must not count as a streak.
    expect(s.alert.state).toBe("ok");
    expect(view(s, T0).seq).toMatchObject({ gaps_open: 0, delivery_ratio: 1 });
  });

  it("sorts a shuffled burst before applying it", () => {
    const s = newDeviceState("cc-fridge-01", 7);
    applyBatch(s, batch([r(1)]));
    const out = applyBatch(s, batch([r(5), r(3), r(4), r(2)]));
    expect(out.counts.accepted).toBe(4);
    expect(s.seq.missing).toEqual([]);
  });

  it("reports rejected readings alongside the good ones", () => {
    const s = newDeviceState("cc-fridge-01", 7);
    const out = applyBatch(s, batch([r(1)], { rejected: [{ seq: 2, index: 1, error: "temp_c out of range" }] }));
    expect(out.counts).toMatchObject({ accepted: 1, rejected: 1 });
    expect(out.results).toContainEqual({ seq: 2, status: "rejected", error: "temp_c out of range" });
  });

  it("a rejected reading still counts as arrived: no permanent gap, and its retry is a duplicate", () => {
    const s = newDeviceState("cc-fridge-01", 7);
    applyBatch(s, batch([r(1), r(3)], { rejected: [{ seq: 2, index: 1, error: "temp_c out of range" }] }));
    expect(s.seq.missing).toEqual([]);
    expect(view(s, T0).seq.delivery_ratio).toBe(1);
    const retry = applyBatch(s, batch([], { rejected: [{ seq: 2, index: 0, error: "temp_c out of range" }] }));
    expect(retry.results).toEqual([{ seq: 2, status: "duplicate" }]);
  });
});

describe("Device state: offline watchdog and reconnect burst", () => {
  it("marks offline only after the threshold, then records the gap and burst on reconnect", () => {
    const s = newDeviceState("cc-fridge-01", 7);
    applyBatch(s, batch([r(1)])); // last_post_at = T0+500
    expect(markOfflineIfQuiet(s, T0 + 500 + 30_000)).toBeUndefined();
    const t = markOfflineIfQuiet(s, T0 + 500 + 75_000);
    expect(t).toMatchObject({ kind: "connectivity", from: "online", to: "offline" });
    expect(markOfflineIfQuiet(s, T0 + 500 + 200_000)).toBeUndefined(); // idempotent (at-least-once alarms)

    const back = applyBatch(s, batch([r(2), r(3), r(4)], { received_at: T0 + 600_000, queue_depth: 17 }));
    expect(back.transitions[0]).toMatchObject({ kind: "connectivity", from: "offline", to: "online" });
    expect(s.connectivity).toMatchObject({ state: "online", last_reconnect_burst: 20, offline_count: 1 });
    expect(s.connectivity.last_gap_ms).toBe(T0 + 600_000 - (T0 + 500));
  });
});

describe("Device state: sequence epochs", () => {
  it("starts fresh duplicate detection when the device's store is wiped", () => {
    const s = newDeviceState("cc-fridge-01", 7);
    applyBatch(s, batch([r(100), r(101)]));
    const out = applyBatch(s, batch([r(0), r(1)], { seq_epoch: 8 }));
    expect(out.counts.accepted).toBe(2);
    expect(out.transitions).toContainEqual(expect.objectContaining({ kind: "seq_epoch", from: "7", to: "8" }));
  });

  it("refuses to go back to a retired epoch (a replayed old request cannot reset dedupe)", () => {
    const s = newDeviceState("cc-fridge-01", 7);
    applyBatch(s, batch([r(100)]));
    applyBatch(s, batch([r(0)], { seq_epoch: 8 }));
    const replay = applyBatch(s, batch([r(101), r(102)], { seq_epoch: 7 }));
    expect(replay.counts).toMatchObject({ accepted: 0, stale: 2 });
    expect(s.seq.epoch).toBe(8);
  });
});

describe("Device state: storable by the actor codec", () => {
  it("never holds the same object twice (the codec rejects shared references)", () => {
    const s = newDeviceState("cc-fridge-01", 7);
    const out1 = applyBatch(s, batch([r(1, 9), r(2, 9), r(3, 9)]));
    queueCommand(s, { id: "c1", type: "set_interval", interval_s: 10, created_at: T0, expires_at: T0 + 3_600_000 });
    const out2 = applyBatch(s, batch([r(5), r(4)]));
    for (const v of [s, out1, out2, view(s, T0)]) expect(() => assertCodecSafe(v)).not.toThrow();
  });
});

describe("Device state: alerts, rejections, commands", () => {
  it("raises an alert through ingest and reports the transition", () => {
    const s = newDeviceState("cc-fridge-01", 7);
    applyBatch(s, batch([r(1, 9), r(2, 9)]));
    const out = applyBatch(s, batch([r(3, 9.4)]));
    expect(out.alert).toBe("too_warm");
    expect(out.transitions).toContainEqual(expect.objectContaining({ kind: "alert", from: "ok", to: "too_warm" }));
  });

  it("keeps a bounded record of auth rejections", () => {
    const s = newDeviceState("cc-fridge-01", 7);
    for (let i = 0; i < 30; i++) noteRejection(s, "bad_signature", T0 + i);
    expect(s.rejections).toHaveLength(20);
    expect(s.totals.auth_failures).toBe(30);
  });

  it("delivers a command until the device acknowledges it", () => {
    const s = newDeviceState("cc-fridge-01", 7);
    queueCommand(s, { id: "c1", type: "set_interval", interval_s: 10, created_at: T0, expires_at: T0 + 3_600_000 });
    expect(applyBatch(s, batch([r(1)])).commands.map((c) => c.id)).toEqual(["c1"]);
    expect(applyBatch(s, batch([r(2)])).commands.map((c) => c.id)).toEqual(["c1"]);
    expect(applyBatch(s, batch([r(3)], { cmd_acks: ["c1"] })).commands).toEqual([]);
  });

  it("measures ingest lag and clock skew", () => {
    const s = newDeviceState("cc-fridge-01", 7);
    const out = applyBatch(s, batch([r(1, 4, T0 - 5_000)], { sent_at: T0 - 120_000, received_at: T0 }));
    expect(out.skew_ms).toBe(120_000); // device clock two minutes slow
    expect(view(s, T0).ingest_lag_ms.p50).toBe(5_000);
  });
});

describe("Device state: a device without a probe (iPhone build)", () => {
  const phone = (seq: number, over: Partial<Reading> = {}): Reading => ({ seq, ts: T0 + seq * 30_000, rsrp_dbm: null, ...over });
  const pbatch = (readings: Reading[]) => batch(readings, { device_id: "iphone-01" });

  it("never raises sensor_fault for readings with no temp_c at all", () => {
    const s = newDeviceState("iphone-01", 7);
    applyBatch(s, pbatch([1, 2, 3, 4, 5].map((n) => phone(n))));
    expect(s.alert.state).toBe("ok");
    expect(s.transitions.filter((t) => t.kind === "alert")).toEqual([]);
  });

  it("records a shock once, at the device's capture time, and keeps the last GPS fix", () => {
    const s = newDeviceState("iphone-01", 7);
    const out = applyBatch(
      s,
      pbatch([phone(1, { accel_peak_g: 0.4, lat: 21.16123, lon: -86.85151, pos_acc_m: 8 }), phone(2, { accel_peak_g: 3.1 })]),
    );
    expect(out.transitions.filter((t) => t.kind === "event")).toEqual([
      { at: T0 + 60_000, kind: "event", from: "-", to: "shock", detail: "peak 3.1 g" },
    ]);
    // A retry of the same reading is a duplicate: no second shock.
    expect(applyBatch(s, pbatch([phone(2, { accel_peak_g: 3.1 })])).transitions).toEqual([]);
    // Reading 2 had no fix, so the one from reading 1 is still the last known position.
    expect(s.last_fix).toEqual({ lat: 21.16123, lon: -86.85151, pos_acc_m: 8, ts: T0 + 30_000 });
    const v = view(s, T0 + 60_000);
    expect(v.last_fix).toEqual(s.last_fix);
    expect(v.recent.map((x) => x.accel_peak_g)).toEqual([0.4, 3.1]);
    assertCodecSafe(s);
  });

  it("records a shock that arrives late, after a dead zone, and says so", () => {
    const s = newDeviceState("iphone-01", 7);
    applyBatch(s, pbatch([phone(1), phone(3, { lat: 21.3, lon: -86.7 })]));
    const out = applyBatch(s, pbatch([phone(2, { accel_peak_g: 4, lat: 21.2, lon: -86.8 })]));
    expect(out.counts.late).toBe(1);
    expect(out.transitions).toEqual([
      { at: T0 + 60_000, kind: "event", from: "-", to: "shock", detail: "peak 4 g at 21.2, -86.8, reported late" },
    ]);
    // The late reading's fix is older than the one already held, so it does not replace it.
    expect(s.last_fix).toMatchObject({ lat: 21.3, ts: T0 + 90_000 });
  });

  it("still runs the temperature alert for a probe that also reports motion", () => {
    const s = newDeviceState("cc-fridge-01", 7);
    applyBatch(s, batch([r(1, 11), r(2, 11), r(3, 11)].map((x) => ({ ...x, accel_peak_g: 0.2 }))));
    expect(s.alert.state).toBe("too_warm");
  });
});
