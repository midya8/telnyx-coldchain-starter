import { describe, expect, it } from "vitest";
import { DEFAULT_ALERT_CONFIG, evaluate, newAlertMachine } from "../src/core/alerts.js";

const cfg = DEFAULT_ALERT_CONFIG; // 2..8 C, 3 to raise, 2 to clear, 0.5 C hysteresis

function run(temps: (number | null)[]) {
  const m = newAlertMachine();
  const transitions = temps.map((t, i) => evaluate(m, t, cfg, i)).filter(Boolean);
  return { m, transitions };
}

describe("alert state machine", () => {
  it("raises too_warm only after 3 consecutive high readings", () => {
    expect(run([9, 9]).m.state).toBe("ok");
    const { m, transitions } = run([9, 9, 9]);
    expect(m.state).toBe("too_warm");
    expect(transitions).toHaveLength(1);
    expect(transitions[0]).toMatchObject({ from: "ok", to: "too_warm", at: 2 });
  });

  it("does not alert when a high streak is broken (door opened briefly)", () => {
    expect(run([9, 9, 5, 9, 9]).m.state).toBe("ok");
  });

  it("clears after 2 readings back in range, not on the first", () => {
    expect(run([9, 9, 9, 5]).m.state).toBe("too_warm");
    expect(run([9, 9, 9, 5, 5]).m.state).toBe("ok");
  });

  it("readings in the hysteresis band neither clear nor raise", () => {
    // 7.8 is in range but within 0.5 of the 8 C threshold: does not count toward clearing.
    expect(run([9, 9, 9, 7.8, 7.8, 7.8]).m.state).toBe("too_warm");
    expect(run([7.9, 7.9, 7.9, 7.9]).m.state).toBe("ok");
  });

  it("raises too_cold below the low threshold", () => {
    expect(run([1, 1.5, 0.2]).m.state).toBe("too_cold");
  });

  it("goes straight from too_warm to too_cold without passing through ok", () => {
    const { m, transitions } = run([9, 9, 9, 1, 1, 1]);
    expect(m.state).toBe("too_cold");
    expect(transitions.map((t) => t!.to)).toEqual(["too_warm", "too_cold"]);
  });

  it("flags a failed probe as sensor_fault and recovers", () => {
    expect(run([5, null, null]).m.state).toBe("ok");
    expect(run([5, null, null, null]).m.state).toBe("sensor_fault");
    expect(run([null, null, null, 5, 5]).m.state).toBe("ok");
  });
});
