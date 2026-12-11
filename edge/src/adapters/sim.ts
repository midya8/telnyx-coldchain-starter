// SIM status from the Telnyx Wireless API, cached in KV.
//
// Device health (is the agent posting?) and connectivity health (is the SIM enabled,
// does it have a data session, how much of its allowance is left?) are different
// questions. The device cannot tell us the second one when it is the thing that broke,
// so we ask the network side directly.

import type { JsonStore } from "./store.js";
import type { SimSnapshot, SimStatusValue } from "../core/types.js";

/** The slice of the Telnyx SDK client we use; env.TELNYX satisfies it. */
export interface TelnyxClientLike {
  simCards: {
    retrieve(id: string): PromiseLike<{ data?: object }>;
    listWirelessConnectivityLogs?(id: string, query?: { "page[size]"?: number }): PromiseLike<{ data?: object[] }>;
    actions: {
      enable(id: string): PromiseLike<unknown>;
      setStandby(id: string): PromiseLike<unknown>;
    };
  };
}

export interface SimProvider {
  readonly kind: "telnyx" | "mock" | "none";
  get(simCardId: string): Promise<SimSnapshot>;
  enable?(simCardId: string): Promise<void>;
  standby?(simCardId: string): Promise<void>;
}

const UNIT_BYTES: Record<string, number> = {
  B: 1,
  KB: 1_000,
  MB: 1_000_000,
  GB: 1_000_000_000,
  KIB: 1_024,
  MIB: 1_048_576,
  GIB: 1_073_741_824,
};

/** "12.5" + "MB" -> bytes. Decimal units, as Telnyx reports them. */
export function toBytes(amount: unknown, unit: unknown): number | undefined {
  const a = typeof amount === "string" ? Number(amount) : typeof amount === "number" ? amount : NaN;
  const u = typeof unit === "string" ? UNIT_BYTES[unit.toUpperCase()] : undefined;
  if (!Number.isFinite(a) || u === undefined) return undefined;
  return Math.round(a * u);
}

const STATUSES = new Set<SimStatusValue>([
  "registering",
  "enabling",
  "enabled",
  "disabling",
  "disabled",
  "data_limit_exceeded",
  "setting_standby",
  "standby",
]);

export function mapSimCard(id: string, d: Record<string, unknown>, now: number): SimSnapshot {
  const status = (d.status ?? {}) as { value?: string; reason?: string };
  const consumed = (d.current_billing_period_consumed_data ?? {}) as { amount?: string; unit?: string };
  const limit = (d.data_limit ?? {}) as { amount?: string; unit?: string };
  const session = d.live_data_session;
  return {
    sim_card_id: id,
    status: STATUSES.has(status.value as SimStatusValue) ? (status.value as SimStatusValue) : "unknown",
    status_reason: status.reason || undefined,
    live_data_session:
      session === "connected" || session === "disconnected" || session === "unknown" ? session : undefined,
    consumed_bytes: toBytes(consumed.amount, consumed.unit),
    limit_bytes: toBytes(limit.amount, limit.unit),
    current_imei: typeof d.current_imei === "string" ? d.current_imei : undefined,
    fetched_at: now,
    source: "telnyx",
  };
}

function latestSession(rows: Array<Record<string, unknown>>): SimSnapshot["last_session"] {
  const key = (r: Record<string, unknown>) => String(r.last_seen ?? r.stop_time ?? r.start_time ?? r.created_at ?? "");
  const r = [...rows].sort((a, b) => key(b).localeCompare(key(a)))[0];
  if (!r) return undefined;
  const s = (v: unknown) => (typeof v === "string" ? v : undefined);
  return {
    rat: s(r.radio_access_technology),
    cell_id: s(r.cell_id),
    last_seen: s(r.last_seen),
    start_time: s(r.start_time),
    stop_time: s(r.stop_time),
  };
}

export class TelnyxSimProvider implements SimProvider {
  readonly kind = "telnyx" as const;
  constructor(
    private readonly client: TelnyxClientLike,
    private readonly cache: JsonStore,
    private readonly ttlSeconds: number,
  ) {}

  async get(simCardId: string): Promise<SimSnapshot> {
    const key = `cache/sim/${simCardId}`;
    const cached = await this.cache.get<SimSnapshot>(key);
    if (cached && Date.now() - cached.fetched_at < this.ttlSeconds * 1000) return cached;

    const res = await this.client.simCards.retrieve(simCardId);
    const snap = mapSimCard(simCardId, (res.data ?? {}) as Record<string, unknown>, Date.now());
    try {
      const logs = await this.client.simCards.listWirelessConnectivityLogs?.(simCardId, { "page[size]": 5 });
      snap.last_session = latestSession((logs?.data ?? []) as Array<Record<string, unknown>>);
    } catch {
      // Connectivity logs are a nice-to-have; the SIM status is what matters.
    }
    await this.cache.put(key, snap, this.ttlSeconds);
    return snap;
  }

  async enable(simCardId: string): Promise<void> {
    await this.client.simCards.actions.enable(simCardId);
    await this.cache.delete(`cache/sim/${simCardId}`);
  }

  async standby(simCardId: string): Promise<void> {
    await this.client.simCards.actions.setStandby(simCardId);
    await this.cache.delete(`cache/sim/${simCardId}`);
  }
}

/**
 * Mock SIMs for local dev, tests and the simulator: state lives in KV under dev/sim/<id>
 * and is changed with PUT /v1/admin/dev/sims/<id>. Defaults to enabled + connected.
 */
export class MockSimProvider implements SimProvider {
  readonly kind = "mock" as const;
  constructor(private readonly store: JsonStore) {}

  async get(simCardId: string): Promise<SimSnapshot> {
    const s = await this.store.get<Partial<SimSnapshot>>(`dev/sim/${simCardId}`);
    return {
      status: "enabled",
      live_data_session: "connected",
      consumed_bytes: 1_250_000,
      limit_bytes: 50_000_000,
      ...s,
      sim_card_id: simCardId,
      fetched_at: Date.now(),
      source: "mock",
    };
  }
  async enable(simCardId: string): Promise<void> {
    const s = (await this.store.get<Partial<SimSnapshot>>(`dev/sim/${simCardId}`)) ?? {};
    await this.store.put(`dev/sim/${simCardId}`, { ...s, status: "enabled" });
  }
  async standby(simCardId: string): Promise<void> {
    const s = (await this.store.get<Partial<SimSnapshot>>(`dev/sim/${simCardId}`)) ?? {};
    await this.store.put(`dev/sim/${simCardId}`, { ...s, status: "standby", live_data_session: "disconnected" });
  }
}

export class NoSimProvider implements SimProvider {
  readonly kind = "none" as const;
  async get(): Promise<SimSnapshot> {
    throw new Error("no Telnyx API binding available (local dev without SIM_PROVIDER=mock)");
  }
}
