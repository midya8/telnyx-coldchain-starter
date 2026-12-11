// Hand-written validator for schema/telemetry.v1.schema.json.
// No dependency in the shipped bundle; test/schema.test.ts checks it agrees with the
// JSON Schema (via Ajv) on a corpus of valid and invalid payloads.
//
// Two levels, on purpose:
//   - the envelope must be valid, or the whole request gets 400;
//   - each reading is validated on its own, so one bad reading (a sensor glitch,
//     a firmware bug) is rejected individually and never blocks the device's queue.

import { RATS, type Envelope, type Reading, type RejectedReading } from "./types.js";

export const DEVICE_ID_RE = /^[a-z0-9][a-z0-9-]{2,62}$/;
const BOOT_ID_RE = /^[a-f0-9]{8,32}$/;
const MIN_TS = 1_000_000_000_000; // ms epoch, 2001-09-09
const MAX_TS = 9_999_999_999_999; // ms epoch, 2286
export const MAX_READINGS_PER_BATCH = 200;

const ENVELOPE_KEYS = new Set([
  "v",
  "device_id",
  "seq_epoch",
  "sent_at",
  "boot_id",
  "fw",
  "queue_depth",
  "cmd_acks",
  "readings",
]);
const READING_KEYS = new Set([
  "seq",
  "ts",
  "temp_c",
  "rsrp_dbm",
  "rsrq_db",
  "sinr_db",
  "rssi_dbm",
  "rat",
  "cell_id",
  "lat",
  "lon",
  "pos_acc_m",
  "accel_peak_g",
]);

type Ok<T> = { ok: true; value: T };
type Err = { ok: false; errors: string[] };

const isObject = (x: unknown): x is Record<string, unknown> =>
  typeof x === "object" && x !== null && !Array.isArray(x);

const isInt = (x: unknown): x is number => typeof x === "number" && Number.isSafeInteger(x);

function checkRange(
  errors: string[],
  path: string,
  value: unknown,
  min: number,
  max: number,
  opts: { integer?: boolean; nullable?: boolean } = {},
): void {
  if (value === null && opts.nullable) return;
  if (typeof value !== "number" || !Number.isFinite(value)) {
    errors.push(`${path}: must be a ${opts.integer ? "integer" : "number"}${opts.nullable ? " or null" : ""}`);
    return;
  }
  if (opts.integer && !Number.isSafeInteger(value)) {
    errors.push(`${path}: must be an integer`);
    return;
  }
  if (value < min || value > max) errors.push(`${path}: must be between ${min} and ${max}`);
}

export function validateEnvelope(input: unknown): Ok<Envelope> | Err {
  const errors: string[] = [];
  if (!isObject(input)) return { ok: false, errors: ["body: must be a JSON object"] };

  for (const k of Object.keys(input)) if (!ENVELOPE_KEYS.has(k)) errors.push(`${k}: unknown field`);

  if (input.v !== 1) errors.push("v: must be 1");
  if (typeof input.device_id !== "string" || !DEVICE_ID_RE.test(input.device_id))
    errors.push("device_id: must match ^[a-z0-9][a-z0-9-]{2,62}$");
  checkRange(errors, "seq_epoch", input.seq_epoch, 1, 4_294_967_295, { integer: true });
  checkRange(errors, "sent_at", input.sent_at, MIN_TS, MAX_TS, { integer: true });

  if (input.boot_id !== undefined && (typeof input.boot_id !== "string" || !BOOT_ID_RE.test(input.boot_id)))
    errors.push("boot_id: must be 8-32 lowercase hex characters");
  if (input.fw !== undefined && (typeof input.fw !== "string" || input.fw.length > 32))
    errors.push("fw: must be a string of at most 32 characters");
  if (input.queue_depth !== undefined) checkRange(errors, "queue_depth", input.queue_depth, 0, Number.MAX_SAFE_INTEGER, { integer: true });
  if (input.cmd_acks !== undefined) {
    if (
      !Array.isArray(input.cmd_acks) ||
      input.cmd_acks.length > 20 ||
      !input.cmd_acks.every((a) => typeof a === "string" && a.length <= 64)
    )
      errors.push("cmd_acks: must be an array of at most 20 strings of at most 64 characters");
  }

  if (!Array.isArray(input.readings)) errors.push("readings: must be an array");
  else if (input.readings.length < 1 || input.readings.length > MAX_READINGS_PER_BATCH)
    errors.push(`readings: must contain 1 to ${MAX_READINGS_PER_BATCH} items`);

  if (errors.length) return { ok: false, errors };
  return { ok: true, value: input as unknown as Envelope };
}

/** Validate one reading. On failure, still report its seq when the seq itself is usable. */
export function validateReading(input: unknown, index: number): Ok<Reading> | { ok: false; rejected: RejectedReading } {
  const errors: string[] = [];
  const p = `readings[${index}]`;
  if (!isObject(input)) {
    return { ok: false, rejected: { seq: null, index, error: `${p}: must be an object` } };
  }
  const seqUsable = isInt(input.seq) && input.seq >= 0;

  for (const k of Object.keys(input)) if (!READING_KEYS.has(k)) errors.push(`${p}.${k}: unknown field`);
  checkRange(errors, `${p}.seq`, input.seq, 0, Number.MAX_SAFE_INTEGER, { integer: true });
  checkRange(errors, `${p}.ts`, input.ts, MIN_TS, MAX_TS, { integer: true });

  // temp_c absent: a device without a probe. null: the probe read failed.
  if ("temp_c" in input) checkRange(errors, `${p}.temp_c`, input.temp_c, -60, 130, { nullable: true });
  if (!("rsrp_dbm" in input)) errors.push(`${p}.rsrp_dbm: required`);
  else checkRange(errors, `${p}.rsrp_dbm`, input.rsrp_dbm, -160, -30, { nullable: true });

  if (input.rsrq_db !== undefined) checkRange(errors, `${p}.rsrq_db`, input.rsrq_db, -40, 10, { nullable: true });
  if (input.sinr_db !== undefined) checkRange(errors, `${p}.sinr_db`, input.sinr_db, -30, 50, { nullable: true });
  if (input.rssi_dbm !== undefined) checkRange(errors, `${p}.rssi_dbm`, input.rssi_dbm, -130, 0, { nullable: true });
  if (input.rat !== undefined && input.rat !== null && !(RATS as readonly unknown[]).includes(input.rat))
    errors.push(`${p}.rat: must be one of ${RATS.join(", ")} or null`);
  if (
    input.cell_id !== undefined &&
    input.cell_id !== null &&
    (typeof input.cell_id !== "string" || input.cell_id.length > 32)
  )
    errors.push(`${p}.cell_id: must be a string of at most 32 characters or null`);

  if (("lat" in input) !== ("lon" in input)) errors.push(`${p}: lat and lon must be sent together`);
  if ("lat" in input) checkRange(errors, `${p}.lat`, input.lat, -90, 90);
  if ("lon" in input) checkRange(errors, `${p}.lon`, input.lon, -180, 180);
  if ("pos_acc_m" in input) {
    if (!("lat" in input)) errors.push(`${p}.pos_acc_m: only with lat and lon`);
    checkRange(errors, `${p}.pos_acc_m`, input.pos_acc_m, 0, 100_000);
  }
  if ("accel_peak_g" in input) checkRange(errors, `${p}.accel_peak_g`, input.accel_peak_g, 0, 50);

  if (errors.length) {
    return {
      ok: false,
      rejected: { seq: seqUsable ? (input.seq as number) : null, index, error: errors.join("; ") },
    };
  }
  return { ok: true, value: input as unknown as Reading };
}

export function splitReadings(readings: unknown[]): { valid: Reading[]; rejected: RejectedReading[] } {
  const valid: Reading[] = [];
  const rejected: RejectedReading[] = [];
  const seen = new Set<number>();
  readings.forEach((r, i) => {
    const res = validateReading(r, i);
    if (!res.ok) {
      rejected.push(res.rejected);
      return;
    }
    // The same seq twice inside one batch is a device bug; keep the first, reject the rest.
    if (seen.has(res.value.seq)) {
      rejected.push({ seq: res.value.seq, index: i, error: `readings[${i}].seq: repeated within batch` });
      return;
    }
    seen.add(res.value.seq);
    valid.push(res.value);
  });
  return { valid, rejected };
}
