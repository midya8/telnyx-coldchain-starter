import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";
import {
  canonicalString,
  deriveDeviceKey,
  readAuthHeaders,
  sha256Hex,
  signCanonical,
  tokenMatches,
  verifyRequest,
} from "../src/core/auth.js";

interface Vector {
  name: string;
  master_key_hex: string;
  device_id: string;
  kid: string;
  timestamp: string;
  body: string;
  device_key_hex: string;
  body_sha256: string;
  canonical: string;
  signature: string;
}
const { cases } = JSON.parse(
  readFileSync(new URL("../../schema/auth-test-vectors.json", import.meta.url), "utf8"),
) as { cases: Vector[] };

describe("shared signing vectors (also checked by the device's Python tests)", () => {
  it.each(cases.map((c) => [c.name, c] as const))("%s", (_n, v) => {
    const key = deriveDeviceKey(v.master_key_hex, v.device_id, v.kid);
    expect(key.toString("hex")).toBe(v.device_key_hex);
    expect(sha256Hex(Buffer.from(v.body, "utf8"))).toBe(v.body_sha256);
    const canonical = canonicalString(v.device_id, v.kid, v.timestamp, v.body_sha256);
    expect(canonical).toBe(v.canonical);
    expect(signCanonical(key, canonical)).toBe(v.signature);
  });
});

describe("verifyRequest", () => {
  const v = cases[0]!;
  const base = {
    headers: { deviceId: v.device_id, kid: v.kid, timestamp: v.timestamp, signature: v.signature },
    rawBody: Buffer.from(v.body, "utf8"),
    now: Number(v.timestamp) + 1000,
    windowMs: 300_000,
    acceptedKids: [v.kid],
    masterKeys: { "1": v.master_key_hex },
  };

  it("accepts a correct signature", () => {
    expect(verifyRequest(base)).toEqual({ ok: true });
  });
  it("rejects a tampered body", () => {
    expect(verifyRequest({ ...base, rawBody: Buffer.from(v.body.replace("4.25", "4.26")) })).toEqual({
      ok: false,
      reason: "bad_signature",
    });
  });
  it("rejects a signature made for another device", () => {
    expect(verifyRequest({ ...base, headers: { ...base.headers, deviceId: "cc-fridge-02" } })).toMatchObject({
      reason: "bad_signature",
    });
  });
  it("rejects a timestamp outside the window (and says so, so the device can fix its clock)", () => {
    expect(verifyRequest({ ...base, now: Number(v.timestamp) + 301_000 })).toMatchObject({
      reason: "timestamp_out_of_window",
    });
  });
  it("rejects a key id the registry no longer accepts", () => {
    expect(verifyRequest({ ...base, acceptedKids: ["1.2"] })).toMatchObject({ reason: "unknown_key" });
  });
  it("reports a missing master key as a server problem, not a device problem", () => {
    expect(verifyRequest({ ...base, masterKeys: {} })).toMatchObject({ reason: "server_key_unavailable" });
  });
});

describe("header parsing and tokens", () => {
  it("requires all four headers in the right shape", () => {
    const h = new Headers({ "x-device-id": "d-01", "x-key-id": "1.1", "x-timestamp": "1764700000123" });
    expect(readAuthHeaders(h)).toBe("missing_headers");
    h.set("x-signature", "zz");
    expect(readAuthHeaders(h)).toBe("malformed_headers");
    h.set("x-signature", "a".repeat(64));
    expect(readAuthHeaders(h)).toMatchObject({ deviceId: "d-01", kid: "1.1" });
    h.set("x-timestamp", "1764700000"); // seconds, not ms
    expect(readAuthHeaders(h)).toBe("malformed_headers");
  });
  it("compares tokens without leaking length or content", () => {
    expect(tokenMatches("abc", "abc")).toBe(true);
    expect(tokenMatches("abc", "abd")).toBe(false);
    expect(tokenMatches(null, "abc")).toBe(false);
    expect(tokenMatches("abc", undefined)).toBe(false);
  });
});
