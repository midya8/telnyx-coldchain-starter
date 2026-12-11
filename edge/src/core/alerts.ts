// Threshold alert state machine for a cold-chain probe (vaccine fridge: 2-8 C).
//
// - Raise too_warm / too_cold after `consecutive` readings beyond the threshold,
//   so a door opened for a few seconds does not page anyone.
// - Clear only after `clear_consecutive` readings back inside the band by at least
//   `hysteresis_c`, so a reading hovering on the threshold does not flap.
// - sensor_fault after `sensor_fault_after` failed reads (temp_c = null): a dead probe
//   must not look like a healthy fridge.
//
// Only readings that advance the sequence ("new") are fed in. Late, out-of-order
// readings are stored but never move the alert state backwards in time.

import type { AlertConfig, AlertStateName } from "./types.js";

export const DEFAULT_ALERT_CONFIG: AlertConfig = {
  temp_high_c: 8,
  temp_low_c: 2,
  consecutive: 3,
  clear_consecutive: 2,
  hysteresis_c: 0.5,
  sensor_fault_after: 3,
  offline_after_s: 75,
  // A phone dropped onto a table or a box knocked over peaks well above 2.5 g; walking
  // and normal handling stay under about 1.5 g.
  shock_g: 2.5,
};

type Kind = "high" | "low" | "normal" | "band" | "null";

export interface AlertMachine {
  state: AlertStateName;
  since: number | null;
  streak: { kind: Kind; count: number };
}

export interface AlertTransition {
  from: AlertStateName;
  to: AlertStateName;
  at: number;
  reason: string;
}

export function newAlertMachine(): AlertMachine {
  return { state: "ok", since: null, streak: { kind: "normal", count: 0 } };
}

function kindOf(temp: number | null, cfg: AlertConfig): Kind {
  if (temp === null) return "null";
  if (temp > cfg.temp_high_c) return "high";
  if (temp < cfg.temp_low_c) return "low";
  if (temp <= cfg.temp_high_c - cfg.hysteresis_c && temp >= cfg.temp_low_c + cfg.hysteresis_c) return "normal";
  return "band";
}

/** Feed one in-order reading. Returns the transition, if any. Mutates m. */
export function evaluate(m: AlertMachine, temp: number | null, cfg: AlertConfig, now: number): AlertTransition | undefined {
  const kind = kindOf(temp, cfg);
  m.streak = m.streak.kind === kind ? { kind, count: m.streak.count + 1 } : { kind, count: 1 };
  const n = m.streak.count;

  let to: AlertStateName | undefined;
  let reason = "";
  if (kind === "null" && n >= cfg.sensor_fault_after && m.state !== "sensor_fault") {
    to = "sensor_fault";
    reason = `${n} consecutive failed sensor reads`;
  } else if (kind === "high" && n >= cfg.consecutive && m.state !== "too_warm") {
    to = "too_warm";
    reason = `${n} consecutive readings above ${cfg.temp_high_c} C (last ${temp} C)`;
  } else if (kind === "low" && n >= cfg.consecutive && m.state !== "too_cold") {
    to = "too_cold";
    reason = `${n} consecutive readings below ${cfg.temp_low_c} C (last ${temp} C)`;
  } else if (m.state === "sensor_fault" && kind !== "null" && n >= cfg.clear_consecutive) {
    to = "ok";
    reason = `sensor recovered (${n} good reads)`;
  } else if ((m.state === "too_warm" || m.state === "too_cold") && kind === "normal" && n >= cfg.clear_consecutive) {
    to = "ok";
    reason = `${n} consecutive readings back in range (last ${temp} C)`;
  }

  if (!to) return undefined;
  const t: AlertTransition = { from: m.state, to, at: now, reason };
  m.state = to;
  m.since = now;
  return t;
}
