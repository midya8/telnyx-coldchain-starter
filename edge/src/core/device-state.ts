// The Device actor's state and every transition on it, as pure functions.
// The actor class (src/device-actor.ts) only loads this state, calls these functions
// and persists the result, so all of the read-modify-write logic is unit-tested
// without the actor runtime (test/device-state.test.ts).

import { evaluate, newAlertMachine, type AlertMachine } from "./alerts.js";
import { classify, commit, newSeqState, DEFAULT_SEQ_WINDOW, type SeqState } from "./seq.js";
import { bumpMinute, median, percentiles, pushSample, sumSince, type MinuteBucket } from "./stats.js";
import type {
  AlertStateName,
  Command,
  IngestBatch,
  IngestOutcome,
  Reading,
  ReadingResult,
  ReadingStatus,
  Transition,
} from "./types.js";

export const WINDOW_SIZE = 120;
const MAX_TRANSITIONS = 50;
const MAX_REJECTIONS = 20;
const MAX_RETIRED_EPOCHS = 10;

export interface StoredReading extends Reading {
  received_at: number;
  late?: true;
}

/** The newest GPS fix seen, kept while later readings arrive without one. */
export interface Fix {
  lat: number;
  lon: number;
  pos_acc_m?: number;
  ts: number;
}

export interface Totals {
  accepted: number;
  late: number;
  duplicate: number;
  stale: number;
  rejected: number;
  auth_failures: number;
  requests: number;
}

export interface DeviceState {
  v: 1;
  device_id: string;
  seq: SeqState;
  retired_epochs: number[];
  latest: StoredReading | null;
  window: StoredReading[];
  first_post_at: number | null;
  last_post_at: number | null;
  last_new_at: number | null;
  last_sent_at: number | null;
  boot_id?: string;
  fw?: string;
  kid?: string;
  queue_depth?: number;
  sim_card_id?: string;
  last_fix?: Fix;
  connectivity: {
    state: "unknown" | "online" | "offline";
    since: number | null;
    offline_count: number;
    last_gap_ms?: number;
    last_reconnect_burst?: number;
  };
  alert: AlertMachine;
  transitions: Transition[];
  totals: Totals;
  minutes: MinuteBucket[];
  lag_ms: number[];
  skew_ms: number[];
  commands: Command[];
  rejections: { at: number; reason: string }[];
  offline_after_s: number;
}

export function newDeviceState(deviceId: string, epoch: number): DeviceState {
  return {
    v: 1,
    device_id: deviceId,
    seq: newSeqState(epoch),
    retired_epochs: [],
    latest: null,
    window: [],
    first_post_at: null,
    last_post_at: null,
    last_new_at: null,
    last_sent_at: null,
    connectivity: { state: "unknown", since: null, offline_count: 0 },
    alert: newAlertMachine(),
    transitions: [],
    totals: { accepted: 0, late: 0, duplicate: 0, stale: 0, rejected: 0, auth_failures: 0, requests: 0 },
    minutes: [],
    lag_ms: [],
    skew_ms: [],
    commands: [],
    rejections: [],
    offline_after_s: 75,
  };
}

function addTransition(s: DeviceState, t: Transition): void {
  s.transitions.push(t);
  if (s.transitions.length > MAX_TRANSITIONS) s.transitions.splice(0, s.transitions.length - MAX_TRANSITIONS);
}

function insertBySeq(window: StoredReading[], r: StoredReading): void {
  let i = window.length;
  while (i > 0 && window[i - 1]!.seq > r.seq) i--;
  window.splice(i, 0, r);
  if (window.length > WINDOW_SIZE) window.splice(0, window.length - WINDOW_SIZE);
}

/** Apply one authenticated, envelope-valid batch. Mutates s. */
export function applyBatch(s: DeviceState, b: IngestBatch, seqWindow = DEFAULT_SEQ_WINDOW): IngestOutcome {
  const now = b.received_at;
  const transitions: Transition[] = [];
  const results: ReadingResult[] = [];
  const counts: Record<ReadingStatus, number> = { accepted: 0, late: 0, duplicate: 0, stale: 0, rejected: 0 };
  const note = (t: Transition) => {
    transitions.push(t);
    addTransition(s, t);
  };

  // Sequence epoch: a wiped device store starts a new epoch. Never go back to a retired
  // one, so a replayed old request cannot reset duplicate detection.
  const epochRetired = s.retired_epochs.includes(b.seq_epoch);
  if (!epochRetired && s.seq.epoch !== b.seq_epoch) {
    if (s.seq.highest >= 0) {
      note({ at: now, kind: "seq_epoch", from: String(s.seq.epoch), to: String(b.seq_epoch), detail: `previous highest seq ${s.seq.highest}` });
      s.retired_epochs.push(s.seq.epoch);
      if (s.retired_epochs.length > MAX_RETIRED_EPOCHS) s.retired_epochs.shift();
    }
    s.seq = newSeqState(b.seq_epoch);
  }

  if (b.boot_id && s.boot_id && b.boot_id !== s.boot_id)
    note({ at: now, kind: "boot", from: s.boot_id, to: b.boot_id, detail: "device agent restarted" });

  // Connectivity: first contact, or recovery from an offline period (a dead zone)
  if (s.connectivity.state !== "online") {
    const prev = s.connectivity.state;
    const gap = s.last_post_at !== null ? now - s.last_post_at : undefined;
    s.connectivity.state = "online";
    s.connectivity.since = now;
    if (prev === "offline") {
      s.connectivity.last_gap_ms = gap;
      s.connectivity.last_reconnect_burst = b.readings.length + (b.queue_depth ?? 0);
      note({
        at: now,
        kind: "connectivity",
        from: "offline",
        to: "online",
        detail: `silent for ${Math.round((gap ?? 0) / 1000)}s; reconnect batch ${b.readings.length} readings, ${b.queue_depth ?? 0} still queued`,
      });
    } else {
      note({ at: now, kind: "connectivity", from: prev, to: "online" });
    }
  }

  // One pass in seq order over good and rejected readings together. A rejected reading
  // with a usable seq still arrived: it is marked seen (so it is neither a gap nor
  // "missing" forever, and its retry is a duplicate), it is just not stored or used.
  type Item = { seq: number; reading?: Reading; error?: string };
  const items: Item[] = [
    ...b.readings.map((r) => ({ seq: r.seq, reading: r })),
    ...b.rejected.filter((x) => x.seq !== null).map((x) => ({ seq: x.seq as number, error: x.error })),
  ].sort((x, y) => x.seq - y.seq);
  for (const rej of b.rejected.filter((x) => x.seq === null)) {
    results.push({ seq: null, status: "rejected", error: rej.error });
    counts.rejected++;
  }

  for (const item of items) {
    if (epochRetired) {
      results.push({ seq: item.seq, status: "stale" });
      counts.stale++;
      continue;
    }
    const cls = classify(s.seq, item.seq, seqWindow);
    if (cls === "duplicate" || cls === "stale") {
      results.push({ seq: item.seq, status: cls });
      counts[cls]++;
      continue;
    }
    commit(s.seq, item.seq, cls, seqWindow);
    const r = item.reading;
    if (!r) {
      results.push({ seq: item.seq, status: "rejected", error: item.error });
      counts.rejected++;
      continue;
    }
    const stored: StoredReading = cls === "late" ? { ...r, received_at: now, late: true } : { ...r, received_at: now };
    insertBySeq(s.window, stored);
    pushSample(s.lag_ms, Math.max(0, now - r.ts));
    if (r.lat !== undefined && r.lon !== undefined && (!s.last_fix || r.ts >= s.last_fix.ts)) {
      s.last_fix = { lat: r.lat, lon: r.lon, ts: r.ts, ...(r.pos_acc_m !== undefined ? { pos_acc_m: r.pos_acc_m } : {}) };
    }
    // A shock is a point event, not a state: it is recorded even when its reading arrives
    // late (queued through a dead zone), stamped with the device's capture time.
    if (r.accel_peak_g !== undefined && r.accel_peak_g >= b.config.shock_g) {
      const where = r.lat !== undefined ? ` at ${r.lat}, ${r.lon}` : "";
      note({ at: r.ts, kind: "event", from: "-", to: "shock", detail: `peak ${r.accel_peak_g} g${where}${cls === "late" ? ", reported late" : ""}` });
    }
    if (cls === "new") {
      // A copy, not the same object as the window entry: the actor storage codec rejects
      // any object reachable twice in one value ("circular reference"), shared or not.
      s.latest = { ...stored };
      s.last_new_at = now;
      // No temp_c at all: the device has no probe, so there is no temperature alert to run.
      if (r.temp_c !== undefined) {
        const t = evaluate(s.alert, r.temp_c, b.config, now);
        if (t) note({ at: now, kind: "alert", from: t.from, to: t.to, detail: t.reason });
      }
      results.push({ seq: r.seq, status: "accepted" });
      counts.accepted++;
    } else {
      results.push({ seq: r.seq, status: "late" });
      counts.late++;
    }
  }

  for (const k of Object.keys(counts) as ReadingStatus[]) {
    s.totals[k] += counts[k];
    bumpMinute(s.minutes, now, k, counts[k]);
  }
  s.totals.requests++;
  bumpMinute(s.minutes, now, "requests");
  pushSample(s.skew_ms, now - b.sent_at, 50);

  s.first_post_at ??= now;
  s.last_post_at = now;
  s.last_sent_at = Math.max(s.last_sent_at ?? 0, b.sent_at);
  s.kid = b.kid;
  if (b.boot_id) s.boot_id = b.boot_id;
  if (b.fw) s.fw = b.fw;
  s.queue_depth = b.queue_depth;
  if (b.sim_card_id) s.sim_card_id = b.sim_card_id;
  s.offline_after_s = b.config.offline_after_s;

  // Downlink commands: drop acknowledged and expired ones, deliver the rest (at least once).
  const acked = new Set(b.cmd_acks ?? []);
  s.commands = s.commands.filter((c) => !acked.has(c.id) && c.expires_at > now);

  return {
    results,
    counts,
    alert: s.alert.state,
    transitions,
    commands: s.commands,
    skew_ms: now - b.sent_at,
  };
}

export function noteRejection(s: DeviceState, reason: string, now: number): void {
  s.rejections.push({ at: now, reason });
  if (s.rejections.length > MAX_REJECTIONS) s.rejections.splice(0, s.rejections.length - MAX_REJECTIONS);
  s.totals.auth_failures++;
  bumpMinute(s.minutes, now, "auth_failures");
}

/** Called from the actor alarm. Marks the device offline if it really has been quiet. */
export function markOfflineIfQuiet(s: DeviceState, now: number): Transition | undefined {
  if (s.connectivity.state === "offline" || s.last_post_at === null) return undefined;
  // Alarms fire with ~1s precision; tolerate an early fire by a second or two.
  if (now - s.last_post_at < s.offline_after_s * 1000 - 2000) return undefined;
  const from = s.connectivity.state;
  s.connectivity.state = "offline";
  s.connectivity.since = now;
  s.connectivity.offline_count++;
  const t: Transition = {
    at: now,
    kind: "connectivity",
    from,
    to: "offline",
    detail: `no POST for ${Math.round((now - s.last_post_at) / 1000)}s (threshold ${s.offline_after_s}s)`,
  };
  addTransition(s, t);
  return t;
}

export function queueCommand(s: DeviceState, cmd: Command): Command {
  s.commands = s.commands.filter((c) => c.type !== cmd.type); // newest command of a type wins
  s.commands.push(cmd);
  return cmd;
}

export interface DeviceStats {
  device_id: string;
  last_post_at: number | null;
  age_s: number | null;
  connectivity: DeviceState["connectivity"]["state"];
  alert: AlertStateName;
  alert_since: number | null;
  latest: StoredReading | null;
  last_fix?: Fix;
  queue_depth?: number;
  last_1m: ReturnType<typeof sumSince>;
  last_15m: ReturnType<typeof sumSince>;
  totals: Totals;
  lag_samples: number[];
  seq: { epoch: number; highest: number; gaps_open: number; lost: number };
  fw?: string;
}

export function stats(s: DeviceState, now: number): DeviceStats {
  return {
    device_id: s.device_id,
    last_post_at: s.last_post_at,
    age_s: s.last_post_at === null ? null : Math.round((now - s.last_post_at) / 1000),
    connectivity: s.connectivity.state,
    alert: s.alert.state,
    alert_since: s.alert.since,
    latest: s.latest,
    last_fix: s.last_fix,
    queue_depth: s.queue_depth,
    last_1m: sumSince(s.minutes, now, 1),
    last_15m: sumSince(s.minutes, now, 15),
    totals: s.totals,
    lag_samples: s.lag_ms.slice(-200),
    seq: { epoch: s.seq.epoch, highest: s.seq.highest, gaps_open: s.seq.missing.length, lost: s.seq.lost },
    fw: s.fw,
  };
}

export function view(s: DeviceState, now: number) {
  // Rejected readings reached us (a data problem, not a transport one), so they count as delivered.
  const delivered = s.totals.accepted + s.totals.late + s.totals.rejected;
  const expected = delivered + s.seq.missing.length + s.seq.lost;
  return {
    device_id: s.device_id,
    sim_card_id: s.sim_card_id,
    fw: s.fw,
    kid: s.kid,
    boot_id: s.boot_id,
    connectivity: { ...s.connectivity, age_s: s.last_post_at === null ? null : Math.round((now - s.last_post_at) / 1000) },
    alert: { state: s.alert.state, since: s.alert.since, streak: s.alert.streak },
    latest: s.latest,
    last_fix: s.last_fix,
    queue_depth: s.queue_depth,
    first_post_at: s.first_post_at,
    last_post_at: s.last_post_at,
    seq: {
      epoch: s.seq.epoch,
      highest: s.seq.highest,
      gaps_open: s.seq.missing.length,
      oldest_gap: s.seq.missing[0] ?? null,
      lost: s.seq.lost,
      delivery_ratio: expected ? Number((delivered / expected).toFixed(4)) : null,
    },
    totals: s.totals,
    last_1m: sumSince(s.minutes, now, 1),
    last_15m: sumSince(s.minutes, now, 15),
    ingest_lag_ms: percentiles(s.lag_ms, [50, 95, 99]),
    clock_skew_ms_median: median(s.skew_ms),
    recent: s.window.slice(-60).map((r) => ({
      seq: r.seq,
      ts: r.ts,
      temp_c: r.temp_c,
      rsrp_dbm: r.rsrp_dbm,
      late: r.late ?? false,
      ...(r.accel_peak_g !== undefined ? { accel_peak_g: r.accel_peak_g } : {}),
    })),
    transitions: s.transitions.slice(-20),
    pending_commands: s.commands,
    recent_rejections: s.rejections.slice(-10),
    offline_after_s: s.offline_after_s,
  };
}

export type DeviceView = ReturnType<typeof view>;
