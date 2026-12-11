// Small, serializable metric primitives kept inside each Device actor's state.
// Everything here is plain data so it survives a put() to actor storage.

export interface MinuteBucket {
  /** Minute index: floor(epoch ms / 60000). */
  m: number;
  accepted: number;
  late: number;
  duplicate: number;
  stale: number;
  rejected: number;
  auth_failures: number;
  requests: number;
}

export type MinuteField = Exclude<keyof MinuteBucket, "m">;

const RING_MINUTES = 60;

export function bumpMinute(ring: MinuteBucket[], now: number, field: MinuteField, n = 1): void {
  if (n === 0) return;
  const m = Math.floor(now / 60_000);
  let b = ring[ring.length - 1];
  if (!b || b.m !== m) {
    b = { m, accepted: 0, late: 0, duplicate: 0, stale: 0, rejected: 0, auth_failures: 0, requests: 0 };
    ring.push(b);
    while (ring.length > RING_MINUTES || (ring.length && ring[0]!.m <= m - RING_MINUTES)) ring.shift();
  }
  b[field] += n;
}

/** Sum each field over the last `minutes` complete-or-current minutes. */
export function sumSince(ring: MinuteBucket[], now: number, minutes: number): Omit<MinuteBucket, "m"> {
  const floor = Math.floor(now / 60_000) - minutes;
  const out = { accepted: 0, late: 0, duplicate: 0, stale: 0, rejected: 0, auth_failures: 0, requests: 0 };
  for (const b of ring) {
    if (b.m <= floor) continue;
    out.accepted += b.accepted;
    out.late += b.late;
    out.duplicate += b.duplicate;
    out.stale += b.stale;
    out.rejected += b.rejected;
    out.auth_failures += b.auth_failures;
    out.requests += b.requests;
  }
  return out;
}

/** Bounded ring of recent samples (e.g. ingest lag in ms). Exact percentiles over the ring. */
export function pushSample(ring: number[], v: number, cap = 500): void {
  ring.push(v);
  if (ring.length > cap) ring.splice(0, ring.length - cap);
}

/** Nearest-rank percentiles. Returns null for an empty sample. */
export function percentiles(values: number[], ps: number[]): Record<string, number | null> {
  const out: Record<string, number | null> = {};
  if (!values.length) {
    for (const p of ps) out[`p${p}`] = null;
    return out;
  }
  const sorted = [...values].sort((a, b) => a - b);
  for (const p of ps) {
    const rank = Math.max(1, Math.ceil((p / 100) * sorted.length));
    out[`p${p}`] = sorted[Math.min(rank, sorted.length) - 1]!;
  }
  return out;
}

export function median(values: number[]): number | null {
  return percentiles(values, [50]).p50 ?? null;
}
