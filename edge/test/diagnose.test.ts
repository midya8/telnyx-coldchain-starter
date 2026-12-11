import { describe, expect, it } from "vitest";
import { diagnose, type DiagnoseInput } from "../src/core/diagnose.js";
import type { SimSnapshot } from "../src/core/types.js";

const NOW = 1_764_700_000_000;
const sim = (over: Partial<SimSnapshot> = {}): SimSnapshot => ({
  sim_card_id: "6b14e151-8493-4fa1-8664-1cc4e6d14158",
  status: "enabled",
  live_data_session: "connected",
  consumed_bytes: 2_000_000,
  limit_bytes: 50_000_000,
  fetched_at: NOW,
  source: "mock",
  ...over,
});
const input = (over: Partial<DiagnoseInput> = {}): DiagnoseInput => ({
  now: NOW,
  registered: true,
  device: { last_post_at: NOW - 10_000, offline_after_s: 75, recent_rejections: [] },
  fleet: { other_devices: 1, freshest_other_id: "canary-01", freshest_other_at: NOW - 5_000 },
  sim: sim(),
  ...over,
});
const quiet = { last_post_at: NOW - 600_000, offline_after_s: 75, recent_rejections: [] };

describe("diagnosis: silent device vs broken ingest vs SIM", () => {
  it("healthy when posting on schedule", () => {
    expect(diagnose(input()).verdict).toBe("healthy");
  });

  it("(c) SIM disabled, standby or over its limit wins over everything else", () => {
    expect(diagnose(input({ device: quiet, sim: sim({ status: "disabled" }) })).verdict).toBe("sim_blocked");
    expect(diagnose(input({ device: quiet, sim: sim({ status: "standby" }) })).verdict).toBe("sim_blocked");
    expect(diagnose(input({ device: quiet, sim: sim({ status: "data_limit_exceeded" }) })).verdict).toBe("sim_blocked");
    expect(diagnose(input({ device: quiet, sim: sim({ consumed_bytes: 50_000_000 }) })).verdict).toBe("sim_out_of_data");
  });

  it("(b) every device quiet at once points at ingest", () => {
    const d = diagnose(input({ device: quiet, fleet: { other_devices: 3, freshest_other_id: "canary-01", freshest_other_at: NOW - 900_000 } }));
    expect(d.verdict).toBe("ingest_suspect");
  });

  it("(a) device quiet while the fleet is fine: radio vs software, from the SIM's data session", () => {
    expect(diagnose(input({ device: quiet, sim: sim({ live_data_session: "disconnected" }) })).verdict).toBe(
      "device_offline_network",
    );
    expect(diagnose(input({ device: quiet })).verdict).toBe("device_app_silent");
    expect(diagnose(input({ device: quiet, sim: null })).verdict).toBe("device_silent");
  });

  it("a device that is talking but refused is not 'silent'", () => {
    const d = diagnose(
      input({ device: { ...quiet, recent_rejections: [{ at: NOW - 20_000, reason: "timestamp_out_of_window" }] } }),
    );
    expect(d.verdict).toBe("device_rejected");
    expect(d.checks.find((c) => c.check === "recent_rejections")!.detail).toMatch(/timestamp_out_of_window/);
  });

  it("warns on data budget before it runs out", () => {
    const d = diagnose(input({ sim: sim({ consumed_bytes: 45_000_000 }) }));
    expect(d.verdict).toBe("healthy");
    expect(d.checks.find((c) => c.check === "sim_data_budget")!.status).toBe("warn");
  });

  it("never seen and unknown devices", () => {
    expect(diagnose(input({ device: { offline_after_s: 75, recent_rejections: [] } })).verdict).toBe("never_seen");
    expect(diagnose(input({ registered: false })).verdict).toBe("unknown_device");
  });

  it("a Wireless API outage degrades the SIM check to unknown instead of failing diagnosis", () => {
    const d = diagnose(input({ device: quiet, sim: { error: "HTTP 503" } }));
    expect(d.verdict).toBe("device_silent");
    expect(d.checks.find((c) => c.check === "sim_status")!.status).toBe("unknown");
  });
});
