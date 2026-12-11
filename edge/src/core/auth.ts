// Device authentication: per-device HMAC-SHA256 request signatures.
//
// Device keys are derived, not stored:
//   K_dev = HMAC-SHA256(MASTER_KEY_v<m>, "coldchain/device-key/v1|<device_id>|<kid>")
// where kid = "<m>.<n>": m = master key version, n = key generation for this device.
// The server keeps only the master key(s) as Telnyx secrets plus, per device in KV,
// the list of accepted kids. Rotating one device = add "<m>.<n+1>", hand the device
// its new key, and the old kid is retired automatically the first time the device
// signs with the new one. Revoking = set revoked or drop all kids.
//
// Each request carries:
//   X-Device-Id, X-Key-Id, X-Timestamp (ms epoch), X-Signature (hex)
//   signature = HMAC-SHA256(K_dev, "CC1\n<device_id>\n<kid>\n<timestamp>\n<sha256(body) hex>")
//
// Replays: the timestamp must be within AUTH_WINDOW_S of server time, and a replayed
// batch inside the window is harmless because readings are deduplicated by seq.
// schema/auth-test-vectors.json is checked by both this module's tests and the
// device's Python tests, so both sides provably compute the same signature.

import { createHash, createHmac, timingSafeEqual } from "node:crypto";

export const SIG_VERSION = "CC1";
const KID_RE = /^(\d{1,4})\.(\d{1,6})$/;
const HEX64_RE = /^[0-9a-f]{64}$/;

export type AuthFailure =
  | "missing_headers"
  | "malformed_headers"
  | "timestamp_out_of_window"
  | "unknown_key"
  | "bad_signature";

export interface AuthHeaders {
  deviceId: string;
  kid: string;
  timestamp: string;
  signature: string;
}

export function deriveDeviceKey(masterKeyHex: string, deviceId: string, kid: string): Buffer {
  const master = Buffer.from(masterKeyHex, "hex");
  if (master.length < 32) throw new Error("master key must be at least 32 bytes of hex");
  return createHmac("sha256", master).update(`coldchain/device-key/v1|${deviceId}|${kid}`).digest();
}

export function sha256Hex(body: Uint8Array | string): string {
  return createHash("sha256").update(body).digest("hex");
}

export function canonicalString(deviceId: string, kid: string, timestamp: string, bodySha256: string): string {
  return `${SIG_VERSION}\n${deviceId}\n${kid}\n${timestamp}\n${bodySha256}`;
}

export function signCanonical(deviceKey: Uint8Array, canonical: string): string {
  return createHmac("sha256", deviceKey).update(canonical).digest("hex");
}

export function parseKid(kid: string): { master: string; generation: number } | null {
  const m = KID_RE.exec(kid);
  return m ? { master: m[1]!, generation: Number(m[2]) } : null;
}

export function readAuthHeaders(h: Headers): AuthHeaders | "missing_headers" | "malformed_headers" {
  const deviceId = h.get("x-device-id");
  const kid = h.get("x-key-id");
  const timestamp = h.get("x-timestamp");
  const signature = h.get("x-signature");
  if (!deviceId || !kid || !timestamp || !signature) return "missing_headers";
  if (!/^\d{13}$/.test(timestamp) || !HEX64_RE.test(signature) || !parseKid(kid)) return "malformed_headers";
  return { deviceId, kid, timestamp, signature };
}

export interface VerifyInput {
  headers: AuthHeaders;
  rawBody: Uint8Array;
  now: number;
  windowMs: number;
  /** Accepted kids for this device, from the registry. */
  acceptedKids: string[];
  /** Master key hex by master version, e.g. { "1": "ab12..." }. */
  masterKeys: Record<string, string>;
}

export type VerifyResult = { ok: true } | { ok: false; reason: AuthFailure | "server_key_unavailable" };

export function verifyRequest(v: VerifyInput): VerifyResult {
  const { headers, now } = v;
  const ts = Number(headers.timestamp);
  if (Math.abs(now - ts) > v.windowMs) return { ok: false, reason: "timestamp_out_of_window" };
  if (!v.acceptedKids.includes(headers.kid)) return { ok: false, reason: "unknown_key" };
  const kid = parseKid(headers.kid);
  const master = kid ? v.masterKeys[kid.master] : undefined;
  if (!master) return { ok: false, reason: "server_key_unavailable" };

  const key = deriveDeviceKey(master, headers.deviceId, headers.kid);
  const expected = Buffer.from(
    signCanonical(key, canonicalString(headers.deviceId, headers.kid, headers.timestamp, sha256Hex(v.rawBody))),
    "hex",
  );
  const got = Buffer.from(headers.signature, "hex");
  if (got.length !== expected.length || !timingSafeEqual(got, expected)) return { ok: false, reason: "bad_signature" };
  return { ok: true };
}

/** Constant-time comparison for bearer tokens (admin / read APIs). */
export function tokenMatches(presented: string | null, expected: string | undefined): boolean {
  if (!presented || !expected) return false;
  const a = createHash("sha256").update(presented).digest();
  const b = createHash("sha256").update(expected).digest();
  return timingSafeEqual(a, b);
}

export function bearer(h: Headers): string | null {
  const v = h.get("authorization");
  if (!v) return null;
  const m = /^Bearer\s+(\S+)$/i.exec(v);
  return m ? m[1]! : null;
}
