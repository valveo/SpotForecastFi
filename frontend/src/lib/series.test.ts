import { describe, expect, it } from "vitest";
import { at, meanBetween, steps, withGaps } from "./series";

const h = (n: number) => new Date(Date.UTC(2026, 11, 10, n)).toISOString();
const row = (n: number, v: number | null, len = 1) => ({ start: h(n), end: h(n + len), v });

describe("steps", () => {
  it("draws each period flat and splits runs at gaps", () => {
    const runs = steps([row(0, 1), row(1, 2), row(2, null), row(3, 4), row(5, 5)], (r) => r.v);
    expect(runs.length).toBe(3);
    expect(runs[0]).toEqual([
      [Date.parse(h(0)), 1],
      [Date.parse(h(1)) - 1, 1],
      [Date.parse(h(1)), 2],
      [Date.parse(h(2)) - 1, 2],
    ]);
    // 3 and 5 are not adjacent (hour 4 is missing): separate runs.
    expect(runs[1]?.length).toBe(2);
    const flat = withGaps(runs);
    expect(flat.filter((p) => p[1] === null).length).toBe(2);
  });

  it("keeps negative prices", () => {
    expect(steps([row(0, -0.5)], (r) => r.v)[0]?.[0]?.[1]).toBe(-0.5);
  });
});

describe("meanBetween", () => {
  it("weights 15-minute and hourly periods by time", () => {
    const q = (m: number, v: number) => ({
      start: new Date(Date.UTC(2026, 11, 10, 0, m)).toISOString(),
      end: new Date(Date.UTC(2026, 11, 10, 0, m + 15)).toISOString(),
      v,
    });
    const rows = [q(0, 1), q(15, 2), q(30, 3), q(45, 4), row(1, 10)];
    expect(meanBetween(rows, (r) => r.v, Date.parse(h(0)), Date.parse(h(2)))).toBeCloseTo((2.5 + 10) / 2);
    expect(meanBetween(rows, (r) => r.v, Date.parse(h(3)), Date.parse(h(4)))).toBeNull();
  });
});

describe("at", () => {
  it("finds the period containing a time", () => {
    const rows = [row(0, 1), row(1, 2)];
    expect(at(rows, Date.parse(h(1)) + 1)?.v).toBe(2);
    expect(at(rows, Date.parse(h(2)))).toBeUndefined();
  });
});
