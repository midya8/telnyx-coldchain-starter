import { describe, expect, it } from "vitest";
import { classify, commit, newSeqState, type SeqState } from "../src/core/seq.js";

function feed(s: SeqState, seq: number, window = 512) {
  const c = classify(s, seq, window);
  if (c === "new" || c === "late") commit(s, seq, c, window);
  return c;
}

describe("sequence tracking", () => {
  it("accepts an in-order stream with no gaps", () => {
    const s = newSeqState(1);
    for (let i = 0; i < 10; i++) expect(feed(s, i)).toBe("new");
    expect(s).toMatchObject({ highest: 9, missing: [], lost: 0 });
  });

  it("uses the first reading as the baseline, not seq 0", () => {
    const s = newSeqState(1);
    expect(feed(s, 1000)).toBe("new");
    expect(s.missing).toEqual([]);
  });

  it("records a gap and fills it when the late reading arrives", () => {
    const s = newSeqState(1);
    feed(s, 1);
    expect(feed(s, 4)).toBe("new");
    expect(s.missing).toEqual([2, 3]);
    expect(feed(s, 3)).toBe("late");
    expect(feed(s, 2)).toBe("late");
    expect(s.missing).toEqual([]);
  });

  it("treats a retry as a duplicate, not a new reading", () => {
    const s = newSeqState(1);
    feed(s, 5);
    feed(s, 6);
    expect(feed(s, 6)).toBe("duplicate");
    expect(feed(s, 5)).toBe("duplicate");
  });

  it("a filled gap cannot be filled twice", () => {
    const s = newSeqState(1);
    feed(s, 1);
    feed(s, 3);
    expect(feed(s, 2)).toBe("late");
    expect(feed(s, 2)).toBe("duplicate");
  });

  it("calls readings older than the window stale, and counts gaps that aged out as lost", () => {
    const s = newSeqState(1);
    feed(s, 0, 8);
    feed(s, 1, 8);
    feed(s, 20, 8); // gap 2..19; the window is (12, 20], so only 13..19 can still arrive
    expect(s.missing).toEqual([13, 14, 15, 16, 17, 18, 19]);
    expect(s.lost).toBe(11);
    expect(feed(s, 3, 8)).toBe("stale");
    expect(feed(s, 12, 8)).toBe("stale");
    expect(feed(s, 13, 8)).toBe("late");
    feed(s, 25, 8); // window moves to (17, 25]: 14..17 age out
    expect(s.missing[0]).toBe(18);
    expect(s.lost).toBe(15);
  });

  it("accepts every seq exactly once under shuffled delivery with retries", () => {
    const s = newSeqState(42);
    const n = 300;
    const deliveries: number[] = [];
    for (let i = 0; i < n; i++) deliveries.push(i, ...(i % 7 === 0 ? [i] : [])); // some retries
    // Deterministic shuffle within blocks of 10: realistic reordering after a reconnect.
    let seed = 7;
    const rand = () => ((seed = (seed * 1103515245 + 12345) % 2 ** 31) / 2 ** 31);
    for (let b = 0; b < deliveries.length; b += 10) {
      const block = deliveries.slice(b, b + 10).sort(() => rand() - 0.5);
      deliveries.splice(b, block.length, ...block);
    }
    // The very first delivery is the baseline; make it seq 0 like a real fresh device.
    deliveries.splice(deliveries.indexOf(0), 1);
    deliveries.unshift(0);

    const accepted = new Set<number>();
    let dupes = 0;
    for (const seq of deliveries) {
      const c = feed(s, seq);
      if (c === "new" || c === "late") {
        expect(accepted.has(seq)).toBe(false);
        accepted.add(seq);
      } else dupes++;
    }
    expect(accepted.size).toBe(n);
    expect(dupes).toBe(deliveries.length - n);
    expect(s.missing).toEqual([]);
    expect(s.lost).toBe(0);
  });
});
