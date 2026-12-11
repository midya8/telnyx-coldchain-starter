// Runtime configuration: env vars (from telnyx.toml [env_vars]), secrets, and the
// live config in KV (config/alerts, config/flags) that can change without a redeploy.

import { DEFAULT_ALERT_CONFIG } from "./core/alerts.js";
import type { AlertConfig } from "./core/types.js";
import type { JsonStore } from "./adapters/store.js";

export interface Flags {
  /** Query the Wireless API for SIM status in device views and diagnosis. */
  sim_checks: boolean;
  /** Allow read APIs (fleet, devices, metrics) without a token. */
  public_read: boolean;
}

export const DEFAULT_FLAGS: Flags = { sim_checks: true, public_read: false };

const num = (v: string | undefined, d: number) => {
  const n = Number(v);
  return v !== undefined && v !== "" && Number.isFinite(n) ? n : d;
};

export function envDefaults(): AlertConfig {
  return {
    ...DEFAULT_ALERT_CONFIG,
    temp_high_c: num(process.env.DEFAULT_TEMP_HIGH_C, DEFAULT_ALERT_CONFIG.temp_high_c),
    temp_low_c: num(process.env.DEFAULT_TEMP_LOW_C, DEFAULT_ALERT_CONFIG.temp_low_c),
    offline_after_s: num(process.env.DEFAULT_OFFLINE_AFTER_S, DEFAULT_ALERT_CONFIG.offline_after_s),
  };
}

export const settings = {
  authWindowMs: () => num(process.env.AUTH_WINDOW_S, 300) * 1000,
  masterKeyVersion: () => process.env.MASTER_KEY_VERSION || "1",
  simCacheTtlS: () => num(process.env.SIM_CACHE_TTL_S, 60),
  kvCacheTtlMs: () => num(process.env.KV_CACHE_TTL_S, 15) * 1000,
  simProvider: () => (process.env.SIM_PROVIDER ?? "telnyx") as "telnyx" | "mock",
};

/** Validate a partial alert config from an admin request. Returns errors, empty if fine. */
export function checkAlertPatch(p: Record<string, unknown>): string[] {
  const errs: string[] = [];
  const allowed = Object.keys(DEFAULT_ALERT_CONFIG);
  for (const [k, v] of Object.entries(p)) {
    if (!allowed.includes(k)) {
      errs.push(`${k}: unknown setting`);
      continue;
    }
    if (typeof v !== "number" || !Number.isFinite(v)) {
      errs.push(`${k}: must be a number`);
      continue;
    }
    if ((k === "temp_high_c" || k === "temp_low_c") && (v < -60 || v > 130)) errs.push(`${k}: must be between -60 and 130`);
    if (k === "hysteresis_c" && (v < 0 || v > 10)) errs.push(`${k}: must be between 0 and 10`);
    if (["consecutive", "clear_consecutive", "sensor_fault_after"].includes(k) && (!Number.isInteger(v) || v < 1 || v > 50))
      errs.push(`${k}: must be an integer from 1 to 50`);
    if (k === "offline_after_s" && (!Number.isInteger(v) || v < 10 || v > 86_400))
      errs.push(`${k}: must be an integer from 10 to 86400`);
    if (k === "shock_g" && (v < 0.5 || v > 20)) errs.push(`${k}: must be between 0.5 and 20`);
  }
  return errs;
}

export async function loadAlertConfig(store: JsonStore): Promise<AlertConfig> {
  const live = (await store.get<Partial<AlertConfig>>("config/alerts")) ?? {};
  const cfg = { ...envDefaults(), ...live };
  // Never act on an inverted band, whatever is in KV.
  if (cfg.temp_high_c <= cfg.temp_low_c) return envDefaults();
  return cfg;
}

export async function loadFlags(store: JsonStore): Promise<Flags> {
  return { ...DEFAULT_FLAGS, ...((await store.get<Partial<Flags>>("config/flags")) ?? {}) };
}

/** Secrets arrive as env vars in every function of the org; [[secrets]] adds env.SECRETS. */
export async function readSecret(
  name: string,
  handle: string,
  secrets: { get(handle: string): Promise<string> } | undefined,
): Promise<string | undefined> {
  const fromEnv = process.env[name];
  if (fromEnv) return fromEnv;
  if (!secrets) return undefined;
  try {
    return await secrets.get(handle);
  } catch {
    return undefined;
  }
}

/** All master keys present: COLDCHAIN_DEVICE_MASTER_KEY_V<n> -> { "<n>": hex }. */
export function masterKeysFromEnv(): Record<string, string> {
  const out: Record<string, string> = {};
  for (const [k, v] of Object.entries(process.env)) {
    const m = /^COLDCHAIN_DEVICE_MASTER_KEY_V(\d+)$/.exec(k);
    if (m && v && /^[0-9a-fA-F]{64,}$/.test(v)) out[m[1]!] = v.toLowerCase();
  }
  return out;
}
