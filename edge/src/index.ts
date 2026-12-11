// coldchain-ingest: the Edge Function in front of the per-device actors.
//
//   POST /v1/telemetry              device ingest (HMAC-signed, see core/auth.ts)
//   GET  /                          live dashboard (HTML; data calls need the read token)
//   GET  /v1/fleet                  fleet signals: readings/min, duplicate rate, lag, staleness
//   GET  /v1/devices                registry + per-device summary
//   GET  /v1/devices/:id            one device: actor state + SIM status
//   GET  /v1/devices/:id/diagnose   silent device vs broken ingest vs SIM problem
//   GET  /metrics                   Prometheus text format
//   GET  /health, /health/*         unauthenticated probes
//   /v1/admin/...                   registry, keys, config, commands, SIM actions (admin token)
//
// Function vs actor vs KV:
//   - Function: stateless per request. Auth, validation, routing, fan-out reads.
//   - Device actor: per-device read-modify-write that must not race (dedupe, alerts, watchdog).
//   - KV: small, read-mostly, shared config: registry, thresholds, flags, SIM status cache.

export { Device } from "./device-actor.js";
import type { Device } from "./device-actor.js";

import type { ActorStub, KvNamespace, RateLimiter } from "@telnyx/edge-runtime";
import { bearer, deriveDeviceKey, parseKid, readAuthHeaders, tokenMatches, verifyRequest } from "./core/auth.js";
import { diagnose } from "./core/diagnose.js";
import { makeLogger } from "./core/log.js";
import type { AlertConfig, Command, DeviceRecord, SimSnapshot } from "./core/types.js";
import { DEVICE_ID_RE, splitReadings, validateEnvelope } from "./core/validate.js";
import {
  checkAlertPatch,
  loadAlertConfig,
  loadFlags,
  masterKeysFromEnv,
  readSecret,
  settings,
  type Flags,
} from "./config.js";
import { CachedStore, MemoryStore, TelnyxKvStore } from "./adapters/store.js";
import { MockSimProvider, NoSimProvider, TelnyxSimProvider, type SimProvider, type TelnyxClientLike } from "./adapters/sim.js";
import { aggregate, mapLimit, prometheus, type FleetRow } from "./fleet.js";
import { DASHBOARD_HTML } from "./dashboard.js";
import { containerCache } from "./state.js";

type DeviceStub = ActorStub &
  Pick<Device, "ingest" | "snapshot" | "stats" | "noteRejected" | "queueCommand" | "resetSequence">;

interface AppEnv {
  DEVICE: { idFromName(name: string): DeviceStub };
  REGISTRY?: KvNamespace;
  TELNYX?: TelnyxClientLike;
  DEVICE_LIMIT?: RateLimiter;
  SECRETS?: { get(handle: string): Promise<string> };
}

const log = makeLogger(process.env.LOG_LEVEL, "ingest");
const MAX_BODY_BYTES = 512 * 1024;

// ---------------------------------------------------------------- per-container state

interface Runtime {
  store: CachedStore;
  sims: SimProvider;
}

function runtime(env: AppEnv): Runtime {
  if (containerCache.rt) return containerCache.rt as Runtime;
  const inner = env.REGISTRY ? new TelnyxKvStore(env.REGISTRY) : new MemoryStore();
  const store = new CachedStore(inner, settings.kvCacheTtlMs());
  let sims: SimProvider;
  if (settings.simProvider() === "mock") sims = new MockSimProvider(inner);
  else if (env.TELNYX) sims = new TelnyxSimProvider(env.TELNYX, inner, settings.simCacheTtlS());
  else sims = new NoSimProvider();
  if (inner.kind === "memory") log("warn", "kv_unavailable", { detail: "no REGISTRY binding (local dev?): using in-memory store" });
  const rt: Runtime = { store, sims };
  containerCache.rt = rt;
  return rt;
}

async function masterKeys(env: AppEnv): Promise<Record<string, string>> {
  const cached = containerCache.masterKeys;
  if (cached && Object.keys(cached).length) return cached;
  const keys = masterKeysFromEnv();
  if (!keys["1"]) {
    const v1 = await readSecret("COLDCHAIN_DEVICE_MASTER_KEY_V1", "DEVICE_MASTER_KEY_V1", env.SECRETS);
    if (v1 && /^[0-9a-fA-F]{64,}$/.test(v1)) keys["1"] = v1.toLowerCase();
  }
  containerCache.masterKeys = keys;
  return keys;
}

// ---------------------------------------------------------------- helpers

const json = (body: unknown, status = 200, headers: Record<string, string> = {}) =>
  new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json", ...headers } });

const deviceStub = (env: AppEnv, id: string) => env.DEVICE.idFromName(id);

async function readJson(req: Request): Promise<Record<string, unknown> | null> {
  try {
    const v = await req.json();
    return v && typeof v === "object" && !Array.isArray(v) ? (v as Record<string, unknown>) : null;
  } catch {
    return null;
  }
}

async function requireRead(req: Request, env: AppEnv, flags: Flags): Promise<Response | null> {
  if (flags.public_read) return null;
  const presented = bearer(req.headers) ?? new URL(req.url).searchParams.get("token");
  const read = await readSecret("COLDCHAIN_READ_TOKEN", "READ_TOKEN", env.SECRETS);
  const admin = await readSecret("COLDCHAIN_ADMIN_TOKEN", "ADMIN_TOKEN", env.SECRETS);
  if (tokenMatches(presented, read) || tokenMatches(presented, admin)) return null;
  return json({ error: "unauthorized", detail: "send Authorization: Bearer <read token>" }, 401, {
    "www-authenticate": "Bearer",
  });
}

async function requireAdmin(req: Request, env: AppEnv): Promise<Response | null> {
  const admin = await readSecret("COLDCHAIN_ADMIN_TOKEN", "ADMIN_TOKEN", env.SECRETS);
  if (!admin) return json({ error: "admin_disabled", detail: "COLDCHAIN_ADMIN_TOKEN is not configured" }, 503);
  if (tokenMatches(bearer(req.headers), admin)) return null;
  return json({ error: "unauthorized" }, 401, { "www-authenticate": "Bearer" });
}

// ---------------------------------------------------------------- ingest

async function ingest(req: Request, env: AppEnv, url: URL): Promise<Response> {
  const t0 = performance.now();
  const now = Date.now();
  const { store } = runtime(env);
  const claimed = req.headers.get("x-device-id") ?? "";
  const reply = (
    status: number,
    body: Record<string, unknown>,
    extra: Record<string, unknown> = {},
    headers: Record<string, string> = {},
  ) => {
    log(status >= 500 ? "error" : "warn", "ingest_rejected", {
      device_id: claimed || undefined,
      http_status: status,
      reason: body.error,
      latency_ms: Math.round(performance.now() - t0),
      ...extra,
    });
    // x-server-time lets a device with a drifting clock correct itself after a 401.
    return json({ ok: false, ...body }, status, { "x-server-time": String(now), ...headers });
  };

  if (env.DEVICE_LIMIT && DEVICE_ID_RE.test(claimed)) {
    const { success } = await env.DEVICE_LIMIT.limit({ key: claimed });
    if (!success) return reply(429, { error: "rate_limited" }, {}, { "retry-after": "10" });
  }

  const raw = new Uint8Array(await req.arrayBuffer());
  if (raw.byteLength > MAX_BODY_BYTES) return reply(413, { error: "payload_too_large", max_bytes: MAX_BODY_BYTES });

  const headers = readAuthHeaders(req.headers);
  if (typeof headers === "string") return reply(401, { error: headers });
  if (!DEVICE_ID_RE.test(headers.deviceId)) return reply(401, { error: "malformed_headers" });

  const rec = await store.get<DeviceRecord>(`devices/${headers.deviceId}`);
  if (!rec) return reply(403, { error: "unknown_device" });
  if (rec.revoked) return reply(403, { error: "revoked" });

  const auth = verifyRequest({
    headers,
    rawBody: raw,
    now,
    windowMs: settings.authWindowMs(),
    acceptedKids: rec.kids,
    masterKeys: await masterKeys(env),
  });
  if (!auth.ok) {
    if (auth.reason === "server_key_unavailable") return reply(503, { error: "server_key_unavailable" }, { kid: headers.kid });
    // Record it on the device so diagnosis can say "talking, but refused".
    await deviceStub(env, headers.deviceId)
      .noteRejected(auth.reason, now)
      .catch((err: unknown) => log("error", "note_rejected_failed", { device_id: headers.deviceId, error: String(err) }));
    return reply(401, { error: auth.reason }, { kid: headers.kid, skew_ms: now - Number(headers.timestamp) });
  }

  let body: unknown;
  try {
    body = JSON.parse(new TextDecoder().decode(raw));
  } catch {
    return reply(400, { error: "invalid_json" });
  }
  const envl = validateEnvelope(body);
  if (!envl.ok) return reply(400, { error: "invalid_envelope", errors: envl.errors.slice(0, 20) });
  if (envl.value.device_id !== headers.deviceId) return reply(400, { error: "device_mismatch" });
  const e = envl.value;
  const { valid, rejected } = splitReadings(e.readings);
  const config = await loadAlertConfig(store);

  const out = await deviceStub(env, e.device_id).ingest({
    device_id: e.device_id,
    kid: headers.kid,
    seq_epoch: e.seq_epoch,
    sent_at: e.sent_at,
    received_at: now,
    boot_id: e.boot_id,
    fw: e.fw,
    queue_depth: e.queue_depth,
    cmd_acks: e.cmd_acks,
    sim_card_id: rec.sim_card_id,
    readings: valid,
    rejected,
    config,
  });

  // Key rotation completes the first time the device signs with its newest key.
  if (rec.kids.length > 1 && headers.kid === rec.kids[0]) {
    await store.put(`devices/${e.device_id}`, { ...rec, kids: [headers.kid], updated_at: now } satisfies DeviceRecord);
    log("info", "key_rotation_completed", { device_id: e.device_id, kid: headers.kid, retired: rec.kids.slice(1) });
  }

  const seqs = valid.map((r) => r.seq);
  log("info", "ingest", {
    device_id: e.device_id,
    seq_min: seqs.length ? Math.min(...seqs) : null,
    seq_max: seqs.length ? Math.max(...seqs) : null,
    readings: e.readings.length,
    ...out.counts,
    outcomes:
      e.readings.length <= 20 ? Object.fromEntries(out.results.map((r) => [String(r.seq ?? "?"), r.status])) : undefined,
    rejected_detail: rejected.length ? rejected.slice(0, 5) : undefined,
    alert: out.alert,
    queue_depth: e.queue_depth,
    skew_ms: out.skew_ms,
    lag_ms_max: valid.length ? Math.max(...valid.map((r) => now - r.ts)) : null,
    bytes: raw.byteLength,
    kid: headers.kid,
    latency_ms: Math.round(performance.now() - t0),
  });

  // Compact on purpose: every response byte crosses the cellular link too.
  // On 200 every reading in the batch is final (accepted, late, duplicate, stale or
  // rejected), so the device deletes the whole batch from its outbox.
  const res: Record<string, unknown> = { ok: true, t: now, n: out.counts, alert: out.alert };
  for (const st of ["duplicate", "late", "stale"] as const) {
    const s = out.results.filter((r) => r.status === st).map((r) => r.seq);
    if (s.length) res[st === "duplicate" ? "dup" : st] = s;
  }
  const rej = out.results.filter((r) => r.status === "rejected").map((r) => ({ seq: r.seq, e: r.error }));
  if (rej.length) res.rej = rej;
  if (out.commands.length) res.cmd = out.commands.map((c) => ({ id: c.id, type: c.type, interval_s: c.interval_s }));
  if (url.searchParams.get("verbose") === "1") {
    res.results = out.results;
    res.transitions = out.transitions;
  }
  return json(res, 200, { "x-server-time": String(now) });
}

// ---------------------------------------------------------------- reads

async function registryRecords(store: CachedStore): Promise<DeviceRecord[]> {
  const keys = await store.list("devices/");
  const recs = await mapLimit(keys, 16, (k) => store.get<DeviceRecord>(k));
  return recs.filter((r): r is DeviceRecord => r !== null);
}

async function fleetRows(env: AppEnv, now: number): Promise<FleetRow[]> {
  const { store } = runtime(env);
  const recs = await registryRecords(store);
  return mapLimit(recs, 16, async (rec) => {
    try {
      const s = await deviceStub(env, rec.device_id).stats(now);
      return { ...(s ?? { device_id: rec.device_id }), label: rec.label, sim_card_id: rec.sim_card_id } as FleetRow;
    } catch (err) {
      return { device_id: rec.device_id, label: rec.label, error: String(err) };
    }
  });
}

async function simFor(env: AppEnv, rec: DeviceRecord, flags: Flags): Promise<SimSnapshot | { error: string } | null> {
  if (!rec.sim_card_id || !flags.sim_checks) return null;
  try {
    return await runtime(env).sims.get(rec.sim_card_id);
  } catch (err) {
    return { error: err instanceof Error ? err.message : String(err) };
  }
}

async function reads(req: Request, env: AppEnv, path: string, url: URL): Promise<Response> {
  const { store } = runtime(env);
  const flags = await loadFlags(store);
  const denied = await requireRead(req, env, flags);
  if (denied) return denied;
  const now = Date.now();

  if (path === "/v1/fleet") {
    const rows = await fleetRows(env, now);
    return json({ summary: aggregate(rows, now), devices: rows.map(({ lag_samples: _l, ...r }) => r) });
  }
  if (path === "/metrics") {
    return new Response(prometheus(await fleetRows(env, now), now), {
      headers: { "content-type": "text/plain; version=0.0.4" },
    });
  }
  if (path === "/v1/devices") {
    return json({ devices: await registryRecords(store) });
  }
  if (path === "/v1/config") {
    return json({ alerts: await loadAlertConfig(store), flags, store: store.kind, sim_provider: runtime(env).sims.kind });
  }

  const m = /^\/v1\/devices\/([a-z0-9-]+)(\/diagnose)?$/.exec(path);
  if (m) {
    const id = m[1]!;
    const rec = await store.get<DeviceRecord>(`devices/${id}`);
    const snap = rec ? await deviceStub(env, id).snapshot(now) : null;
    if (!m[2]) {
      if (!rec) return json({ error: "unknown_device" }, 404);
      const sim = url.searchParams.get("sim") === "0" ? null : await simFor(env, rec, flags);
      return json({ registry: { ...rec, kids: rec.kids }, state: snap, sim });
    }
    // Diagnose: compare against every other device (including any canary).
    const others = rec ? (await fleetRows(env, now)).filter((r) => r.device_id !== id && !r.error) : [];
    const freshest = others
      .filter((r) => r.last_post_at)
      .sort((a, b) => (b.last_post_at ?? 0) - (a.last_post_at ?? 0))[0];
    const sim = rec ? await simFor(env, rec, flags) : null;
    const d = diagnose({
      now,
      registered: !!rec,
      device: snap
        ? {
            last_post_at: snap.last_post_at ?? undefined,
            offline_after_s: snap.offline_after_s,
            queue_depth: snap.queue_depth,
            recent_rejections: snap.recent_rejections,
          }
        : rec
          ? { offline_after_s: (await loadAlertConfig(store)).offline_after_s, recent_rejections: [] }
          : null,
      fleet: {
        other_devices: others.length,
        freshest_other_id: freshest?.device_id,
        freshest_other_at: freshest?.last_post_at ?? undefined,
      },
      sim,
    });
    log("info", "diagnose", { device_id: id, verdict: d.verdict });
    return json({ device_id: id, at: now, ...d, sim });
  }
  return json({ error: "not_found" }, 404);
}

// ---------------------------------------------------------------- admin

function newKid(prev: string | undefined): string {
  const master = settings.masterKeyVersion();
  const gen = prev ? (parseKid(prev)?.generation ?? 0) + 1 : 1;
  return `${master}.${gen}`;
}

async function issueKey(env: AppEnv, deviceId: string, kid: string): Promise<string | Response> {
  const keys = await masterKeys(env);
  const master = keys[parseKid(kid)!.master];
  if (!master) return json({ error: "server_key_unavailable", detail: `no COLDCHAIN_DEVICE_MASTER_KEY_V${parseKid(kid)!.master}` }, 503);
  return deriveDeviceKey(master, deviceId, kid).toString("hex");
}

async function admin(req: Request, env: AppEnv, path: string): Promise<Response> {
  const denied = await requireAdmin(req, env);
  if (denied) return denied;
  const { store, sims } = runtime(env);
  const now = Date.now();
  const audit = (action: string, fields: Record<string, unknown>) => log("info", "admin", { action, ...fields });

  if (path === "/v1/admin/config") {
    if (req.method === "GET") return json({ alerts: await loadAlertConfig(store), flags: await loadFlags(store) });
    if (req.method === "PUT") {
      const b = await readJson(req);
      if (!b) return json({ error: "invalid_json" }, 400);
      const alerts = (b.alerts ?? {}) as Record<string, unknown>;
      const flags = (b.flags ?? {}) as Record<string, unknown>;
      const errs = checkAlertPatch(alerts);
      for (const [k, v] of Object.entries(flags))
        if (!["sim_checks", "public_read"].includes(k) || typeof v !== "boolean") errs.push(`flags.${k}: unknown flag or not a boolean`);
      if (errs.length) return json({ error: "invalid_config", errors: errs }, 400);
      if (Object.keys(alerts).length) {
        const cur = (await store.fresh<Partial<AlertConfig>>("config/alerts")) ?? {};
        const next = { ...cur, ...alerts };
        const merged = { ...(await loadAlertConfig(store)), ...next };
        if (merged.temp_high_c <= merged.temp_low_c) return json({ error: "invalid_config", errors: ["temp_high_c must be above temp_low_c"] }, 400);
        await store.put("config/alerts", next);
      }
      if (Object.keys(flags).length) {
        const cur = (await store.fresh<Partial<Flags>>("config/flags")) ?? {};
        await store.put("config/flags", { ...cur, ...flags });
      }
      audit("config_updated", { alerts, flags });
      return json({ alerts: await loadAlertConfig(store), flags: await loadFlags(store) });
    }
  }

  const dev = /^\/v1\/admin\/devices\/([a-z0-9][a-z0-9-]{2,62})(?:\/(rotate-key|revoke|commands|reset-seq))?$/.exec(path);
  if (dev) {
    const id = dev[1]!;
    const action = dev[2];
    const key = `devices/${id}`;
    const rec = await store.fresh<DeviceRecord>(key);

    if (!action && req.method === "PUT") {
      const b = (await readJson(req)) ?? {};
      const sim = typeof b.sim_card_id === "string" ? b.sim_card_id : undefined;
      const label = typeof b.label === "string" ? b.label.slice(0, 64) : undefined;
      if (sim !== undefined && !/^[0-9a-fA-F-]{8,64}$/.test(sim)) return json({ error: "invalid_sim_card_id" }, 400);
      if (rec) {
        const next: DeviceRecord = { ...rec, sim_card_id: sim ?? rec.sim_card_id, label: label ?? rec.label, updated_at: now };
        await store.put(key, next);
        audit("device_updated", { device_id: id });
        return json({ registry: next });
      }
      const kid = newKid(undefined);
      const deviceKey = await issueKey(env, id, kid);
      if (deviceKey instanceof Response) return deviceKey;
      const next: DeviceRecord = { device_id: id, sim_card_id: sim, label, kids: [kid], created_at: now, updated_at: now };
      await store.put(key, next);
      audit("device_registered", { device_id: id, kid, sim_card_id: sim });
      return json({ registry: next, credentials: { device_id: id, kid, device_key: deviceKey } }, 201);
    }
    if (!action && req.method === "DELETE") {
      await store.delete(key);
      audit("device_deleted", { device_id: id });
      return json({ deleted: id });
    }
    if (!rec) return json({ error: "unknown_device" }, 404);

    if (action === "rotate-key" && req.method === "POST") {
      const kid = newKid(rec.kids[0]);
      const deviceKey = await issueKey(env, id, kid);
      if (deviceKey instanceof Response) return deviceKey;
      const next: DeviceRecord = { ...rec, kids: [kid, ...rec.kids].slice(0, 3), updated_at: now };
      await store.put(key, next);
      audit("key_rotation_started", { device_id: id, kid, still_accepted: next.kids.slice(1) });
      return json({ registry: next, credentials: { device_id: id, kid, device_key: deviceKey } });
    }
    if (action === "revoke" && req.method === "POST") {
      const next: DeviceRecord = { ...rec, revoked: true, updated_at: now };
      await store.put(key, next);
      audit("device_revoked", { device_id: id });
      return json({ registry: next });
    }
    if (action === "commands" && req.method === "POST") {
      const b = (await readJson(req)) ?? {};
      const interval = b.interval_s;
      if (b.type !== "set_interval" || typeof interval !== "number" || !Number.isInteger(interval) || interval < 5 || interval > 3600)
        return json({ error: "invalid_command", detail: 'expected {"type":"set_interval","interval_s":5..3600}' }, 400);
      const cmd: Command = {
        id: `cmd-${now.toString(36)}`,
        type: "set_interval",
        interval_s: interval,
        created_at: now,
        expires_at: now + 3_600_000,
      };
      await deviceStub(env, id).queueCommand(cmd);
      audit("command_queued", { device_id: id, command: cmd });
      return json({ queued: cmd }, 202);
    }
    if (action === "reset-seq" && req.method === "POST") {
      const b = (await readJson(req)) ?? {};
      const epoch = typeof b.seq_epoch === "number" ? b.seq_epoch : 1;
      await deviceStub(env, id).resetSequence(epoch);
      audit("seq_reset", { device_id: id, seq_epoch: epoch });
      return json({ reset: id, seq_epoch: epoch });
    }
  }

  const simAction = /^\/v1\/admin\/sims\/([0-9a-fA-F-]{8,64})\/(enable|standby)$/.exec(path);
  if (simAction && req.method === "POST") {
    const [, simId, action] = simAction;
    try {
      if (action === "enable") await sims.enable?.(simId!);
      else await sims.standby?.(simId!);
    } catch (err) {
      return json({ error: "wireless_api_error", detail: err instanceof Error ? err.message : String(err) }, 502);
    }
    audit(`sim_${action}`, { sim_card_id: simId });
    return json({ sim_card_id: simId, requested: action }, 202);
  }

  const devSim = /^\/v1\/admin\/dev\/sims\/([0-9a-fA-F-]{8,64})$/.exec(path);
  if (devSim && req.method === "PUT") {
    if (sims.kind !== "mock") return json({ error: "mock_sims_disabled", detail: "only with SIM_PROVIDER=mock" }, 409);
    const b = (await readJson(req)) ?? {};
    await store.put(`dev/sim/${devSim[1]}`, b);
    return json({ sim_card_id: devSim[1], mock: b });
  }

  return json({ error: "not_found" }, 404);
}

// ---------------------------------------------------------------- entry point

export default {
  async fetch(req: Request, env: AppEnv): Promise<Response> {
    const url = new URL(req.url);
    const path = url.pathname.length > 1 ? url.pathname.replace(/\/+$/, "") : url.pathname;
    try {
      if (path === "/health" || path.startsWith("/health/")) return new Response("ok");
      if (path === "/v1/telemetry") {
        if (req.method !== "POST") return json({ error: "method_not_allowed" }, 405, { allow: "POST" });
        return await ingest(req, env, url);
      }
      if (path === "/" && req.method === "GET")
        return new Response(DASHBOARD_HTML, { headers: { "content-type": "text/html; charset=utf-8" } });
      if (path.startsWith("/v1/admin/")) return await admin(req, env, path);
      if (req.method === "GET") return await reads(req, env, path, url);
      return json({ error: "not_found" }, 404);
    } catch (err) {
      log("error", "unhandled", { path, method: req.method, error: err instanceof Error ? err.stack : String(err) });
      return json({ ok: false, error: "internal" }, 500, { "x-server-time": String(Date.now()) });
    }
  },
};
