// Device: one Stateful Actor instance per device_id.
//
// Why an actor (not KV, not the function): every batch is a read-modify-write over
// the same small state (dedupe window, rolling window, alert streak, offline timer).
// The actor runtime guarantees one instance per name and one call at a time, so two
// overlapping requests from the same device (a retry racing the original, two
// connections after a reconnect) can never interleave and double-count or lose a gap.
// KV is last-writer-wins and has no compare-and-set, so it would race here.
//
// The logic lives in core/device-state.ts (pure, unit-tested); this class only
// loads, applies, persists and arms the offline watchdog alarm.

import { StatefulActor, type AlarmInfo } from "@telnyx/edge-runtime";
import {
  applyBatch,
  markOfflineIfQuiet,
  newDeviceState,
  noteRejection,
  queueCommand,
  stats,
  view,
  type DeviceState,
  type DeviceStats,
  type DeviceView,
} from "./core/device-state.js";
import { makeLogger } from "./core/log.js";
import type { Command, IngestBatch, IngestOutcome } from "./core/types.js";

const STATE_KEY = "state";
const log = makeLogger(process.env.LOG_LEVEL, "device-actor");

export class Device extends StatefulActor {
  /** In-memory cache of storage. Safe because the runtime runs one instance per name. */
  private cached: DeviceState | undefined;

  private async _load(): Promise<DeviceState | undefined> {
    if (this.cached) return this.cached;
    this.cached = await this.ctx.storage.get<DeviceState>(STATE_KEY);
    return this.cached;
  }

  private async _save(s: DeviceState): Promise<void> {
    try {
      await this.ctx.storage.put(STATE_KEY, s);
      this.cached = s;
    } catch (err) {
      // Never let the cache drift from what is durable.
      this.cached = undefined;
      throw err;
    }
  }

  async ingest(batch: IngestBatch): Promise<IngestOutcome> {
    const s = (await this._load()) ?? newDeviceState(batch.device_id, batch.seq_epoch);
    const out = applyBatch(s, batch);
    await this._save(s);
    // Offline watchdog: every batch pushes the alarm out. If it ever fires, the device
    // went quiet for offline_after_s and is marked offline (heartbeat watchdog).
    await this.ctx.storage.setAlarm(batch.received_at + batch.config.offline_after_s * 1000);
    for (const t of out.transitions) log("info", "transition", { device_id: batch.device_id, ...t });
    return out;
  }

  async snapshot(now: number): Promise<DeviceView | null> {
    const s = await this._load();
    return s ? view(s, now) : null;
  }

  async stats(now: number): Promise<DeviceStats | null> {
    const s = await this._load();
    return s ? stats(s, now) : null;
  }

  /** A request claiming this device id failed authentication. Bounded state, no amplification. */
  async noteRejected(reason: string, at: number): Promise<void> {
    const s = (await this._load()) ?? newDeviceState(this.ctx.id, 1);
    noteRejection(s, reason, at);
    await this._save(s);
  }

  async queueCommand(cmd: Command): Promise<Command> {
    const s = (await this._load()) ?? newDeviceState(this.ctx.id, 1);
    queueCommand(s, cmd);
    await this._save(s);
    return cmd;
  }

  /** Admin recovery: forget the dedupe window (e.g. after replacing a device's storage by hand). */
  async resetSequence(epoch: number): Promise<void> {
    const s = await this._load();
    if (!s) return;
    s.seq = { epoch, highest: -1, missing: [], lost: 0 };
    s.transitions.push({ at: Date.now(), kind: "seq_epoch", from: "admin", to: String(epoch), detail: "manual reset" });
    await this._save(s);
  }

  override async alarm(info: AlarmInfo): Promise<void> {
    try {
      const s = await this._load();
      if (!s) return;
      const t = markOfflineIfQuiet(s, Date.now());
      if (!t) return;
      await this._save(s);
      log("warn", "device_offline", { device_id: s.device_id, retry: info.retryCount, ...t });
    } catch (err) {
      // A throwing alarm is retried 3 times and then deleted; log instead and let the
      // next batch re-arm it.
      log("error", "alarm_failed", { device_id: this.ctx.id, error: String(err) });
    }
  }
}
