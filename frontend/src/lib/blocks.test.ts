import { describe, expect, it } from "vitest";
import { leadDay, partBounds, splitHorizon } from "./blocks";

interface Row {
  start: string;
  end: string;
  state: string;
  p: number | null;
  lo: number | null;
  hi: number | null;
}

const TZ = "Europe/Helsinki";

/** Hourly forecast rows from `from` for `hours` hours; value = hour index. */
function rows(from: string, hours: number, state = "forecast"): Row[] {
  const t0 = Date.parse(from);
  return Array.from({ length: hours }, (_, i) => ({
    start: new Date(t0 + i * 3600e3).toISOString(),
    end: new Date(t0 + (i + 1) * 3600e3).toISOString(),
    state,
    p: i,
    lo: i - 1,
    hi: i + 2,
  }));
}

const split = (r: Row[], now: number) =>
  splitHorizon(r, now, TZ, (x) => x.p, (x) => x.lo, (x) => x.hi);

describe("D+4..D+5 blocks", () => {
  // Now: Wed 9.12.2026 10:00 local (08:00Z). D+4 = 13.12, D+5 = 14.12.
  const now = Date.parse("2026-12-09T08:00:00Z");

  it("counts lead days in the site time zone", () => {
    expect(leadDay("2026-12-09T21:59:00Z", now, TZ)).toBe(0);
    expect(leadDay("2026-12-09T22:00:00Z", now, TZ)).toBe(1);
    expect(leadDay("2026-12-09T22:00:00Z", now, "UTC")).toBe(0);
  });

  it("keeps D+1..D+3 hourly and folds D+4..D+5 into night/day/evening", () => {
    // From local midnight 10.12 to the end of D+5: 5 days of hourly rows.
    const r = rows("2026-12-09T22:00:00Z", 5 * 24);
    const { hourly, blocks } = split(r, now);
    expect(hourly).toHaveLength(3 * 24);
    expect(blocks.map((b) => `${b.day} ${b.part}`)).toEqual([
      "2026-12-13 night",
      "2026-12-13 day",
      "2026-12-13 evening",
      "2026-12-14 night",
      "2026-12-14 day",
      "2026-12-14 evening",
    ]);
    const first = blocks[0]!;
    expect(first.start).toBe("2026-12-12T22:00:00.000Z");
    expect(first.end).toBe("2026-12-13T06:00:00.000Z");
    expect(first.lead).toBe(4);
    // Hours 72..79: mean 75.5, band means 74.5..77.5.
    expect(first.mid).toBeCloseTo(75.5);
    expect(first.low).toBeCloseTo(74.5);
    expect(first.high).toBeCloseTo(77.5);
  });

  it("drops a block that is only partly covered", () => {
    // Rows end at 13.12 11:00 local: the day block 08-16 is incomplete.
    const r = rows("2026-12-09T22:00:00Z", 3 * 24 + 11);
    const { blocks } = split(r, now);
    expect(blocks.map((b) => b.part)).toEqual(["night"]);
  });

  it("drops a block with a missing hour and shows no band without P10/P90", () => {
    const r = rows("2026-12-12T22:00:00Z", 24);
    r[2]!.p = null;
    r[10]!.lo = null;
    const { blocks } = split(r, now);
    expect(blocks.map((b) => b.part)).toEqual(["day", "evening"]);
    expect(blocks[0]!.low).toBeNull();
    expect(blocks[1]!.low).not.toBeNull();
  });

  it("never folds confirmed prices", () => {
    const r = rows("2026-12-12T22:00:00Z", 24, "confirmed");
    const { hourly, blocks } = split(r, now);
    expect(hourly).toHaveLength(24);
    expect(blocks).toHaveLength(0);
  });

  it("gives the DST night block 7 or 9 hours", () => {
    const spring = partBounds("2026-03-29", TZ);
    expect((spring.night[1] - spring.night[0]) / 3600e3).toBe(7);
    expect((spring.day[1] - spring.day[0]) / 3600e3).toBe(8);
    const fall = partBounds("2026-10-25", TZ);
    expect((fall.night[1] - fall.night[0]) / 3600e3).toBe(9);
    expect(new Date(fall.day[0]).toISOString()).toBe("2026-10-25T06:00:00.000Z");
    // A full 25-hour day of rows gives three complete blocks.
    const fallNow = Date.parse("2026-10-21T09:00:00Z");
    const { blocks } = split(rows("2026-10-24T21:00:00Z", 25), fallNow);
    expect(blocks).toHaveLength(3);
    expect(blocks[0]!.mid).toBeCloseTo(4); // hours 0..8
  });
});

describe("block boundaries in other site zones", () => {
  it("uses local wall times even when DST changes after the morning", () => {
    // America/Havana switches at 00:00 -> 01:00 on 2026-03-08; Chile (America/Santiago) at 24:00.
    const b = partBounds("2026-03-08", "America/Havana");
    expect(new Date(b.day[0]).toISOString()).toBe("2026-03-08T12:00:00.000Z"); // 08:00 CDT
    const nepal = partBounds("2026-06-10", "Asia/Kathmandu"); // +05:45
    expect(new Date(nepal.night[0]).toISOString()).toBe("2026-06-09T18:15:00.000Z");
    expect(new Date(nepal.day[0]).toISOString()).toBe("2026-06-10T02:15:00.000Z");
  });

  it("keeps hourly UTC rows that cross local midnight in both days' blocks", () => {
    const now = Date.parse("2026-06-05T06:00:00Z");
    const start = Date.parse("2026-06-09T18:00:00Z"); // 23:45 local, D+4 in Kathmandu
    const list: Row[] = Array.from({ length: 30 }, (_, i) => ({
      start: new Date(start + i * 3600e3).toISOString(),
      end: new Date(start + (i + 1) * 3600e3).toISOString(),
      state: "forecast",
      p: 1,
      lo: 0,
      hi: 2,
    }));
    const { blocks } = splitHorizon(list, now, "Asia/Kathmandu", (r) => r.p, (r) => r.lo, (r) => r.hi);
    // 2026-06-10 00:00..24:00 local is fully covered: all three blocks are shown.
    expect(blocks.filter((b) => b.day === "2026-06-10")).toHaveLength(3);
  });
});

describe("the row that crosses from the last hourly day into D+4", () => {
  it("also counts for the first D+4 block (Asia/Kolkata, +05:30)", () => {
    const tz = "Asia/Kolkata";
    const now = Date.parse("2026-06-05T06:00:00Z"); // 11:30 local on 5.6: D+4 = 9.6
    const start = Date.parse("2026-06-08T12:00:00Z"); // 17:30 local on D+3
    const list: Row[] = Array.from({ length: 36 }, (_, i) => ({
      start: new Date(start + i * 3600e3).toISOString(),
      end: new Date(start + (i + 1) * 3600e3).toISOString(),
      state: "forecast",
      p: 1,
      lo: 0,
      hi: 2,
    }));
    const { hourly, blocks } = splitHorizon(list, now, tz, (r) => r.p, (r) => r.lo, (r) => r.hi);
    // 18:00-19:00Z = 23:30 on D+3 .. 00:30 on D+4: listed hourly, and part of the D+4 night block.
    expect(hourly.some((r) => r.start === "2026-06-08T18:00:00.000Z")).toBe(true);
    expect(blocks.filter((b) => b.day === "2026-06-09").map((b) => b.part)).toEqual(["night", "day", "evening"]);
  });
});
