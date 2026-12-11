// The hand-written validator (shipped in the bundle) and the published JSON Schema
// (what devices and docs follow) must agree. This runs both over the same corpus.
import { readFileSync } from "node:fs";
import { Ajv2020 } from "ajv/dist/2020.js";
import { describe, expect, it } from "vitest";
import { splitReadings, validateEnvelope } from "../src/core/validate.js";

const schema = JSON.parse(readFileSync(new URL("../../schema/telemetry.v1.schema.json", import.meta.url), "utf8"));
const ajv = new Ajv2020({ allErrors: true, strict: true });
const ajvValidate = ajv.compile(schema);

/** Our verdict for a whole batch: envelope valid AND every reading valid. */
function oursValid(x: unknown): boolean {
  const e = validateEnvelope(x);
  if (!e.ok) return false;
  return splitReadings(e.value.readings).rejected.length === 0;
}

const reading = { seq: 1, ts: 1764700000000, temp_c: 4.2, rsrp_dbm: -97 };
const env = (over: Record<string, unknown> = {}, readings: unknown[] = [reading]) => ({
  v: 1,
  device_id: "cc-fridge-01",
  seq_epoch: 123,
  sent_at: 1764700000100,
  readings,
  ...over,
});

const valid: [string, unknown][] = [
  ["minimal", env()],
  ["all optional envelope fields", env({ boot_id: "deadbeef", fw: "0.1.0", queue_depth: 3, cmd_acks: ["cmd-1"] })],
  ["null metrics (sensor fail, no LTE)", env({}, [{ ...reading, temp_c: null, rsrp_dbm: null }])],
  ["full reading", env({}, [{ ...reading, rsrq_db: -11, sinr_db: 8.5, rssi_dbm: -65, rat: "LTE-M", cell_id: "0x1a2b" }])],
  ["rat null", env({}, [{ ...reading, rat: null }])],
  ["200 readings", env({}, Array.from({ length: 200 }, (_, i) => ({ ...reading, seq: i })))],
  ["no temp_c: a device without a probe", env({}, [{ seq: 1, ts: 1764700000000, rsrp_dbm: -97 }])],
  [
    "iPhone build: position and motion, no probe, no RSRP",
    env({}, [{ seq: 1, ts: 1764700000000, rsrp_dbm: null, rat: "LTE", lat: 21.16123, lon: -86.85151, pos_acc_m: 8, accel_peak_g: 1.12 }]),
  ],
  ["position without accuracy, alongside a temperature", env({}, [{ ...reading, lat: -33.9, lon: 151.2, accel_peak_g: 0 }])],
];

const invalid: [string, unknown][] = [
  ["not an object", [1, 2]],
  ["wrong version", env({ v: 2 })],
  ["uppercase device id", env({ device_id: "CC-FRIDGE" })],
  ["short device id", env({ device_id: "ab" })],
  ["seq_epoch zero", env({ seq_epoch: 0 })],
  ["sent_at in seconds", env({ sent_at: 1764700000 })],
  ["unknown envelope field", env({ extra: true })],
  ["empty readings", env({}, [])],
  ["201 readings", env({}, Array.from({ length: 201 }, (_, i) => ({ ...reading, seq: i })))],
  ["boot id not hex", env({ boot_id: "xyz12345" })],
  ["missing rsrp", env({}, [{ seq: 1, ts: 1764700000000, temp_c: 4.2 }])],
  ["lat without lon", env({}, [{ ...reading, lat: 21.1 }])],
  ["lon out of range", env({}, [{ ...reading, lat: 0, lon: 181 }])],
  ["accuracy without a position", env({}, [{ ...reading, pos_acc_m: 5 }])],
  ["position as null", env({}, [{ ...reading, lat: null, lon: null }])],
  ["negative peak g", env({}, [{ ...reading, accel_peak_g: -0.1 }])],
  ["temp out of range", env({}, [{ ...reading, temp_c: 300 }])],
  ["temp as string", env({}, [{ ...reading, temp_c: "4.2" }])],
  ["fractional seq", env({}, [{ ...reading, seq: 1.5 }])],
  ["negative seq", env({}, [{ ...reading, seq: -1 }])],
  ["rsrp positive", env({}, [{ ...reading, rsrp_dbm: 5 }])],
  ["unknown rat", env({}, [{ ...reading, rat: "5G-ish" }])],
  ["unknown reading field", env({}, [{ ...reading, humidity: 40 }])],
];

describe("validator agrees with the JSON Schema", () => {
  it.each(valid)("valid: %s", (_name, payload) => {
    expect(ajvValidate(payload), JSON.stringify(ajvValidate.errors)).toBe(true);
    expect(oursValid(payload)).toBe(true);
  });
  it.each(invalid)("invalid: %s", (_name, payload) => {
    expect(ajvValidate(payload)).toBe(false);
    expect(oursValid(payload)).toBe(false);
  });
});

describe("per-reading rejection", () => {
  it("rejects only the bad reading and keeps its seq so the device can drop it", () => {
    const e = validateEnvelope(env({}, [reading, { ...reading, seq: 2, temp_c: 999 }, { ...reading, seq: 3 }]));
    expect(e.ok).toBe(true);
    const { valid: ok, rejected } = splitReadings((e as { value: { readings: unknown[] } }).value.readings);
    expect(ok.map((r) => r.seq)).toEqual([1, 3]);
    expect(rejected).toEqual([{ seq: 2, index: 1, error: "readings[1].temp_c: must be between -60 and 130" }]);
  });

  it("rejects a seq repeated inside one batch", () => {
    const { valid: ok, rejected } = splitReadings([reading, reading]);
    expect(ok).toHaveLength(1);
    expect(rejected[0]!.error).toMatch(/repeated within batch/);
  });
});
