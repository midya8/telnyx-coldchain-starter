// Per-device sequence tracking: tells a new reading from a retry, a late arrival
// from a replay, and counts readings that never arrived.
//
// The device assigns seq at capture time and persists it with the reading, so a
// retry after a lost ACK carries the same seq. The server keeps:
//   highest  - the highest seq accepted so far
//   missing  - seqs below highest that have not arrived yet (gaps), sorted, bounded
//   lost     - gaps that fell out of the window and can no longer be filled
//
// Classification of an incoming seq:
//   seq > highest                          -> "new"
//   seq < highest and still in missing     -> "late"   (out-of-order: accepted, fills a gap)
//   seq within the window, not missing     -> "duplicate" (retry or replay: ignored, acknowledged)
//   seq older than the window              -> "stale"  (cannot tell; ignored, acknowledged)
//
// Unlike a plain "seq <= lastSeq means duplicate" check, out-of-order delivery after a
// reconnect burst is not silently dropped.

export const DEFAULT_SEQ_WINDOW = 512;

export interface SeqState {
  epoch: number;
  /** -1 until the first reading of this epoch. */
  highest: number;
  missing: number[];
  lost: number;
}

export type SeqClass = "new" | "late" | "duplicate" | "stale";

export function newSeqState(epoch: number): SeqState {
  return { epoch, highest: -1, missing: [], lost: 0 };
}

function indexOf(sorted: number[], x: number): number {
  let lo = 0;
  let hi = sorted.length - 1;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    const v = sorted[mid]!;
    if (v === x) return mid;
    if (v < x) lo = mid + 1;
    else hi = mid - 1;
  }
  return -1;
}

export function classify(s: SeqState, seq: number, window = DEFAULT_SEQ_WINDOW): SeqClass {
  if (seq > s.highest) return "new";
  if (indexOf(s.missing, seq) !== -1) return "late";
  if (seq <= s.highest - window) return "stale";
  return "duplicate";
}

/** Apply an accepted seq ("new" or "late") to the state. Mutates and returns s. */
export function commit(s: SeqState, seq: number, cls: "new" | "late", window = DEFAULT_SEQ_WINDOW): SeqState {
  if (cls === "late") {
    const i = indexOf(s.missing, seq);
    if (i !== -1) s.missing.splice(i, 1);
    return s;
  }
  if (s.highest < 0) {
    // First reading of this epoch: it is the baseline. Earlier seqs were never ours to expect.
    s.highest = seq;
    return s;
  }
  const gapStart = s.highest + 1;
  const gapEnd = seq - 1;
  if (gapEnd >= gapStart) {
    // The window covers (highest - window, highest]; gaps older than that are lost at once.
    const from = Math.max(gapStart, seq - window + 1);
    s.lost += from - gapStart;
    for (let x = from; x <= gapEnd; x++) s.missing.push(x);
  }
  s.highest = seq;
  const floor = s.highest - window;
  let evicted = 0;
  while (evicted < s.missing.length && s.missing[evicted]! <= floor) evicted++;
  if (evicted) {
    s.missing.splice(0, evicted);
    s.lost += evicted;
  }
  return s;
}
