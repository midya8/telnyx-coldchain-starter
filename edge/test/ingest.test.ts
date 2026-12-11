// End-to-end through the real fetch handler and the real Device actor class, with the
// runtime and KV replaced by in-process fakes (test/fake-runtime.ts).
import { afterAll, beforeEach, describe, expect, it } from "vitest";
import worker, { Device } from "../src/index.js";
import { canonicalString, deriveDeviceKey, sha256Hex, signCanonical } from "../src/core/auth.js";
import { resetContainerCache } from "../src/state.js";
import { FakeActorNamespace, FakeKv } from "./fake-runtime.js";

const MASTER = "11".repeat(32);
const ADMIN = "admin-token-for-tests";
const READ = "read-token-for-tests";
const SIM_ID = "6b14e151-8493-4fa1-8664-1cc4e6d14158";
const BASE = "https://coldchain.test";

const saved = { ...process.env };
let env: { DEVICE: FakeActorNamespace; REGISTRY: FakeKv };

beforeEach(() => {
  process.env.COLDCHAIN_DEVICE_MASTER_KEY_V1 = MASTER;
  process.env.COLDCHAIN_ADMIN_TOKEN = ADMIN;
  process.env.COLDCHAIN_READ_TOKEN = READ;
  process.env.SIM_PROVIDER = "mock";
  process.env.KV_CACHE_TTL_S = "0";
  process.env.LOG_LEVEL = "error";
  resetContainerCache();
  env = { DEVICE: new FakeActorNamespace(Device), REGISTRY: new FakeKv() };
});
afterAll(() => {
  process.env = saved;
});

const call = (path: string, init: RequestInit = {}) =>
  worker.fetch(new Request(BASE + path, init), env as never);
const adminCall = (path: string, method: string, body?: unknown) =>
  call(path, {
    method,
    headers: { authorization: `Bearer ${ADMIN}`, "content-type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
const readCall = (path: string) => call(path, { headers: { authorization: `Bearer ${READ}` } });

async function register(id: string, sim = SIM_ID): Promise<{ kid: string; key: Buffer }> {
  const res = await adminCall(`/v1/admin/devices/${id}`, "PUT", { sim_card_id: sim, label: "test fridge" });
  expect(res.status).toBe(201);
  const body = (await res.json()) as { credentials: { kid: string; device_key: string } };
  return { kid: body.credentials.kid, key: Buffer.from(body.credentials.device_key, "hex") };
}

function signed(id: string, cred: { kid: string; key: Buffer }, payload: unknown, opts: { ts?: number; body?: string } = {}) {
  const body = opts.body ?? JSON.stringify(payload);
  const ts = String(opts.ts ?? Date.now());
  const sig = signCanonical(cred.key, canonicalString(id, cred.kid, ts, sha256Hex(Buffer.from(body))));
  return call("/v1/telemetry", {
    method: "POST",
    headers: { "content-type": "application/json", "x-device-id": id, "x-key-id": cred.kid, "x-timestamp": ts, "x-signature": sig },
    body,
  });
}

const now = () => Date.now();
const reading = (seq: number, temp: number | null = 4.5) => ({ seq, ts: now() - 1000, temp_c: temp, rsrp_dbm: -98, rat: "LTE" });
const envelope = (id: string, readings: unknown[], over: Record<string, unknown> = {}) => ({
  v: 1,
  device_id: id,
  seq_epoch: 99,
  sent_at: now(),
  readings,
  ...over,
});

describe("ingest end to end", () => {
  it("registers a device, derives the same key the server will verify, and ingests", async () => {
    const cred = await register("cc-fridge-01");
    expect(cred.kid).toBe("1.1");
    expect(cred.key.equals(deriveDeviceKey(MASTER, "cc-fridge-01", "1.1"))).toBe(true);

    const res = await signed("cc-fridge-01", cred, envelope("cc-fridge-01", [reading(1), reading(2)]));
    expect(res.status).toBe(200);
    const body = (await res.json()) as Record<string, unknown>;
    expect(body).toMatchObject({ ok: true, n: { accepted: 2, duplicate: 0 }, alert: "ok" });
    expect(body).not.toHaveProperty("dup"); // compact: only exceptions are listed
  });

  it("handles a retry (lost ACK), out-of-order delivery and a bad reading in one session", async () => {
    const cred = await register("cc-fridge-01");
    await signed("cc-fridge-01", cred, envelope("cc-fridge-01", [reading(1), reading(4)]));
    const retry = (await (await signed("cc-fridge-01", cred, envelope("cc-fridge-01", [reading(4)]))).json()) as Record<string, unknown>;
    expect(retry).toMatchObject({ n: { duplicate: 1 }, dup: [4] });

    const mixed = await signed(
      "cc-fridge-01",
      cred,
      envelope("cc-fridge-01", [reading(3), reading(2), { ...reading(5), temp_c: 500 }]),
    );
    const m = (await mixed.json()) as { n: Record<string, number>; late: number[]; rej: { seq: number }[] };
    expect(m.n).toMatchObject({ late: 2, rejected: 1 });
    expect(m.late).toEqual([2, 3]);
    expect(m.rej[0]!.seq).toBe(5);

    const dev = (await (await readCall("/v1/devices/cc-fridge-01?sim=0")).json()) as { state: { seq: Record<string, number> } };
    // seq 5 was rejected but did arrive: it is seen (highest 5), not a gap.
    expect(dev.state.seq).toMatchObject({ highest: 5, gaps_open: 0, delivery_ratio: 1 });
  });

  it("rejects bad signatures, unknown devices and skewed clocks, and records the rejection", async () => {
    const cred = await register("cc-fridge-01");
    const wrongKey = { kid: cred.kid, key: Buffer.alloc(32, 7) };
    const bad = await signed("cc-fridge-01", wrongKey, envelope("cc-fridge-01", [reading(1)]));
    expect(bad.status).toBe(401);
    expect(await bad.json()).toMatchObject({ error: "bad_signature" });

    const skewed = await signed("cc-fridge-01", cred, envelope("cc-fridge-01", [reading(1)]), { ts: now() - 3_600_000 });
    expect(skewed.status).toBe(401);
    expect(skewed.headers.get("x-server-time")).toMatch(/^\d{13}$/);

    const unknown = await signed("cc-ghost-99", cred, envelope("cc-ghost-99", [reading(1)]));
    expect(unknown.status).toBe(403);

    const diag = (await (await readCall("/v1/devices/cc-fridge-01/diagnose")).json()) as { verdict: string };
    expect(diag.verdict).toBe("device_rejected");
  });

  it("refuses a body for another device even with a valid signature for this one", async () => {
    const cred = await register("cc-fridge-01");
    await register("cc-fridge-02");
    const res = await signed("cc-fridge-01", cred, envelope("cc-fridge-02", [reading(1)]));
    expect(res.status).toBe(400);
    expect(await res.json()).toMatchObject({ error: "device_mismatch" });
  });

  it("returns 400 with reasons for a malformed envelope", async () => {
    const cred = await register("cc-fridge-01");
    const notJson = await signed("cc-fridge-01", cred, null, { body: "{not json" });
    expect(notJson.status).toBe(400);
    const res = await signed("cc-fridge-01", cred, { v: 1, device_id: "cc-fridge-01", readings: [] });
    expect(res.status).toBe(400);
    const body = (await res.json()) as { errors: string[] };
    expect(body.errors.join(" ")).toMatch(/seq_epoch/);
  });

  it("raises an alert using thresholds changed in KV without a redeploy", async () => {
    const cred = await register("cc-fridge-01");
    const cfg = await adminCall("/v1/admin/config", "PUT", { alerts: { temp_high_c: 6 } });
    expect(cfg.status).toBe(200);
    const res = await signed("cc-fridge-01", cred, envelope("cc-fridge-01", [reading(1, 6.5), reading(2, 6.6), reading(3, 6.7)]));
    expect(((await res.json()) as { alert: string }).alert).toBe("too_warm");
    const bad = await adminCall("/v1/admin/config", "PUT", { alerts: { temp_high_c: 1 } });
    expect(bad.status).toBe(400); // would invert the band
  });

  it("rotates a key: both keys work until the device uses the new one", async () => {
    const old = await register("cc-fridge-01");
    const rot = (await (await adminCall("/v1/admin/devices/cc-fridge-01/rotate-key", "POST")).json()) as {
      credentials: { kid: string; device_key: string };
    };
    const fresh = { kid: rot.credentials.kid, key: Buffer.from(rot.credentials.device_key, "hex") };
    expect(fresh.kid).toBe("1.2");
    expect((await signed("cc-fridge-01", old, envelope("cc-fridge-01", [reading(1)]))).status).toBe(200);
    expect((await signed("cc-fridge-01", fresh, envelope("cc-fridge-01", [reading(2)]))).status).toBe(200);
    // Rotation completed: the old key is now refused.
    expect((await signed("cc-fridge-01", old, envelope("cc-fridge-01", [reading(3)]))).status).toBe(401);
  });

  it("delivers a downlink command until acknowledged", async () => {
    const cred = await register("cc-fridge-01");
    const q = await adminCall("/v1/admin/devices/cc-fridge-01/commands", "POST", { type: "set_interval", interval_s: 10 });
    expect(q.status).toBe(202);
    const r1 = (await (await signed("cc-fridge-01", cred, envelope("cc-fridge-01", [reading(1)]))).json()) as { cmd: { id: string }[] };
    expect(r1.cmd[0]).toMatchObject({ type: "set_interval", interval_s: 10 });
    const r2 = (await (await signed("cc-fridge-01", cred, envelope("cc-fridge-01", [reading(2)], { cmd_acks: [r1.cmd[0]!.id] }))).json()) as Record<string, unknown>;
    expect(r2).not.toHaveProperty("cmd");
  });

  it("goes offline via the actor alarm and diagnoses a SIM in standby", async () => {
    const cred = await register("cc-fridge-01");
    await register("canary-01", "aaaaaaaa-0000-4000-8000-000000000001");
    await signed("cc-fridge-01", cred, envelope("cc-fridge-01", [reading(1)]));
    // Pretend 2 minutes passed: rewind the device's last_post_at, then fire its alarm.
    const inst = env.DEVICE.instances.get("cc-fridge-01")!;
    const st = inst.storage.data.get("state") as { last_post_at: number };
    st.last_post_at -= 120_000;
    env.DEVICE.evict("cc-fridge-01"); // also proves state is reloaded from storage
    await env.DEVICE.fireAlarm("cc-fridge-01");
    const view = (await (await readCall("/v1/devices/cc-fridge-01?sim=0")).json()) as { state: { connectivity: { state: string } } };
    expect(view.state.connectivity.state).toBe("offline");

    await adminCall(`/v1/admin/sims/${SIM_ID}/standby`, "POST");
    const d = (await (await readCall("/v1/devices/cc-fridge-01/diagnose")).json()) as { verdict: string };
    expect(d.verdict).toBe("sim_blocked");
  });

  it("serves fleet metrics, Prometheus text, and protects read and admin APIs", async () => {
    const cred = await register("cc-fridge-01");
    await signed("cc-fridge-01", cred, envelope("cc-fridge-01", [reading(1), reading(2)]));
    await signed("cc-fridge-01", cred, envelope("cc-fridge-01", [reading(2)]));
    const fleet = (await (await readCall("/v1/fleet")).json()) as { summary: Record<string, unknown> };
    expect(fleet.summary).toMatchObject({ devices: 1, readings_per_min: { last_1m: 2 }, duplicate_rate_15m: 0.3333 });
    const prom = await (await readCall("/metrics")).text();
    expect(prom).toContain('coldchain_readings_total{device="cc-fridge-01",status="duplicate"} 1');

    expect((await call("/v1/fleet")).status).toBe(401);
    expect((await call("/v1/admin/config", { method: "GET" })).status).toBe(401);
    expect((await call("/health/readiness")).status).toBe(200);
    expect((await call("/")).headers.get("content-type")).toMatch(/text\/html/);
  });
});
