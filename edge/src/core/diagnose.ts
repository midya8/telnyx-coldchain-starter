// "Why is this device quiet?" Separates the three failure classes the brief asks about:
//   (a) the device went silent          -> device-side: power, radio, agent crash
//   (b) ingest broke                    -> our side: function / actor / KV
//   (c) the SIM is disabled or out of data -> connectivity account side
// using signals that do not depend on the device being able to talk:
//   - this device's last authenticated POST (Device actor)
//   - every other device's freshness, including a canary (fleet view)
//   - Telnyx Wireless API: SIM status, live data session, data used vs limit
//   - recent auth rejections for this device id (talking, but refused)

import type { SimSnapshot } from "./types.js";

export type Verdict =
  | "healthy"
  | "sim_blocked"
  | "sim_out_of_data"
  | "device_rejected"
  | "device_offline_network"
  | "device_app_silent"
  | "device_silent"
  | "ingest_suspect"
  | "never_seen"
  | "unknown_device";

export type CheckStatus = "pass" | "warn" | "fail" | "unknown";

export interface Check {
  check: string;
  status: CheckStatus;
  detail: string;
}

export interface DiagnoseInput {
  now: number;
  registered: boolean;
  device: {
    last_post_at?: number;
    offline_after_s: number;
    queue_depth?: number;
    recent_rejections: { at: number; reason: string }[];
  } | null;
  fleet: {
    other_devices: number;
    freshest_other_id?: string;
    freshest_other_at?: number;
  };
  /** null: no SIM mapped or SIM checks disabled. */
  sim: SimSnapshot | { error: string } | null;
}

export interface Diagnosis {
  verdict: Verdict;
  summary: string;
  checks: Check[];
  next_steps: string[];
}

const BLOCKED: Record<string, string> = {
  disabled: "SIM is disabled",
  disabling: "SIM is being disabled",
  standby: "SIM is in standby",
  setting_standby: "SIM is being put in standby",
  data_limit_exceeded: "SIM exceeded its data limit",
};

const fmtAge = (ms: number) => (ms < 120_000 ? `${Math.round(ms / 1000)}s` : `${Math.round(ms / 60_000)}min`);
const mb = (b: number) => `${(b / 1_000_000).toFixed(2)} MB`;

export function diagnose(i: DiagnoseInput): Diagnosis {
  const checks: Check[] = [];
  const next: string[] = [];

  if (!i.registered) {
    return {
      verdict: "unknown_device",
      summary: "This device id is not in the registry.",
      checks: [{ check: "registry", status: "fail", detail: "no devices/<id> entry in KV" }],
      next_steps: ["Register it: PUT /v1/admin/devices/<id> with its sim_card_id."],
    };
  }

  // 1. Device freshness
  const thresholdMs = (i.device?.offline_after_s ?? 75) * 1000;
  const last = i.device?.last_post_at;
  const age = last !== undefined ? i.now - last : undefined;
  const fresh = age !== undefined && age <= thresholdMs;
  if (age === undefined) checks.push({ check: "device_freshness", status: "fail", detail: "never posted" });
  else
    checks.push({
      check: "device_freshness",
      status: fresh ? "pass" : "fail",
      detail: `last authenticated POST ${fmtAge(age)} ago (offline after ${i.device!.offline_after_s}s)`,
    });

  // 2. Recent auth rejections: the device may be talking but being refused
  const window = Math.max(thresholdMs, 10 * 60_000);
  const rejections = (i.device?.recent_rejections ?? []).filter((r) => i.now - r.at <= window);
  if (rejections.length) {
    const reasons = [...new Set(rejections.map((r) => r.reason))].join(", ");
    checks.push({
      check: "recent_rejections",
      status: "fail",
      detail: `${rejections.length} rejected request(s) in the last ${fmtAge(window)}: ${reasons}`,
    });
  } else checks.push({ check: "recent_rejections", status: "pass", detail: "none" });

  // 3. Fleet / canary: is ingest working for anyone else?
  const fleetWindow = 2 * thresholdMs;
  const othersFresh =
    i.fleet.freshest_other_at !== undefined ? i.now - i.fleet.freshest_other_at <= fleetWindow : undefined;
  if (i.fleet.other_devices === 0)
    checks.push({ check: "fleet_ingest", status: "unknown", detail: "no other device or canary to compare against" });
  else if (othersFresh)
    checks.push({
      check: "fleet_ingest",
      status: "pass",
      detail: `${i.fleet.freshest_other_id} posted ${fmtAge(i.now - i.fleet.freshest_other_at!)} ago`,
    });
  else
    checks.push({
      check: "fleet_ingest",
      status: "fail",
      detail: `no device in the fleet (${i.fleet.other_devices} others) posted in the last ${fmtAge(fleetWindow)}`,
    });

  // 4. SIM (Telnyx Wireless API)
  let simBlocked: string | undefined;
  let simOutOfData = false;
  let session: "connected" | "disconnected" | "unknown" | undefined;
  if (i.sim === null) {
    checks.push({ check: "sim_status", status: "unknown", detail: "no SIM mapped for this device, or SIM checks disabled" });
  } else if ("error" in i.sim) {
    checks.push({ check: "sim_status", status: "unknown", detail: `Wireless API error: ${i.sim.error}` });
  } else {
    const s = i.sim;
    simBlocked = BLOCKED[s.status];
    checks.push({
      check: "sim_status",
      status: simBlocked ? "fail" : s.status === "enabled" ? "pass" : "warn",
      detail: `${s.status}${s.status_reason ? ` (${s.status_reason})` : ""}`,
    });
    session = s.live_data_session;
    checks.push({
      check: "sim_data_session",
      status: session === "connected" ? "pass" : session === "disconnected" ? "fail" : "unknown",
      detail: `${session ?? "unknown"}${s.last_session?.rat ? `, last RAT ${s.last_session.rat}` : ""}${
        s.last_session?.last_seen ? `, network last saw it ${s.last_session.last_seen}` : ""
      }`,
    });
    if (s.consumed_bytes !== undefined && s.limit_bytes) {
      const ratio = s.consumed_bytes / s.limit_bytes;
      simOutOfData = ratio >= 1;
      checks.push({
        check: "sim_data_budget",
        status: ratio >= 1 ? "fail" : ratio >= 0.8 ? "warn" : "pass",
        detail: `${mb(s.consumed_bytes)} of ${mb(s.limit_bytes)} this billing period (${Math.round(ratio * 100)}%)`,
      });
    } else if (s.consumed_bytes !== undefined) {
      checks.push({ check: "sim_data_budget", status: "warn", detail: `${mb(s.consumed_bytes)} used, no data limit set` });
    }
  }

  if ((i.device?.queue_depth ?? 0) > 50)
    checks.push({ check: "device_backlog", status: "warn", detail: `${i.device!.queue_depth} readings queued on device at last POST` });

  // Verdict, most specific first
  const res = (verdict: Verdict, summary: string): Diagnosis => ({ verdict, summary, checks, next_steps: next });

  if (simBlocked) {
    next.push("Re-enable the SIM (portal, or POST /v1/admin/sims/<sim_card_id>/enable) or raise its data limit.");
    return res("sim_blocked", `${simBlocked}: the device cannot reach the network, whatever its own state.`);
  }
  if (simOutOfData) {
    next.push("Raise the SIM / SIM group data limit, or lower the reporting rate.");
    return res("sim_out_of_data", "The SIM has used its whole data allowance for this billing period.");
  }
  if (fresh) {
    return res("healthy", "The device is reporting on schedule.");
  }
  if (rejections.length) {
    next.push("Look at the rejection reasons: timestamp_out_of_window means the device clock is wrong; unknown_key or bad_signature means its key does not match the registry.");
    return res("device_rejected", "The device is reaching us, but its requests are being refused.");
  }
  if (age === undefined) {
    next.push("Check the device was provisioned with this device_id, key id and ingest URL.");
    return res("never_seen", "The device is registered but has never posted an authenticated request.");
  }
  if (i.fleet.other_devices > 0 && othersFresh === false) {
    next.push("Check `telnyx-edge logs coldchain-ingest --since 15m` and `telnyx-edge metrics coldchain-ingest --errors`.");
    return res("ingest_suspect", "Every device went quiet at once: suspect the ingest path, not the devices.");
  }
  if (session === "disconnected") {
    next.push("Check power and antenna, then coverage at the device's location. The SIM is fine.");
    return res("device_offline_network", "The SIM has no live data session: the device is off, out of coverage, or its modem is down.");
  }
  if (session === "connected") {
    next.push("The modem is online. Check the agent: `journalctl -u coldchain-agent -n 100` on the device.");
    return res("device_app_silent", "The SIM has a live data session but the agent is not posting: suspect the device software.");
  }
  next.push("Run the canary (simulator --scenario canary) to confirm ingest is up, and check the SIM in the portal.");
  return res("device_silent", "The device stopped posting; not enough signal to say whether it is the device or the network.");
}
