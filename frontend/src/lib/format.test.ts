import { describe, expect, it } from "vitest";
import { localDay, localMidnight, nextLocalMidnight } from "./format";

const h = (s: string) => Date.parse(s);

describe("days in the site time zone", () => {
  it("finds local midnight, also on 23- and 25-hour days", () => {
    // Helsinki spring forward on 29.3.2026: the day starts 28.3 22:00Z and ends 29.3 21:00Z (23 h).
    const start = h("2026-03-28T22:00:00Z");
    const end = nextLocalMidnight(start + 1, "Europe/Helsinki");
    expect(new Date(end).toISOString()).toBe("2026-03-29T21:00:00.000Z");
    expect((end - start) / 3600e3).toBe(23);
    // Fall back on 25.10.2026: 25 hours.
    const s2 = h("2026-10-24T21:00:00Z");
    expect((nextLocalMidnight(s2 + 1, "Europe/Helsinki") - s2) / 3600e3).toBe(25);
    // UTC has no DST.
    expect(new Date(nextLocalMidnight(h("2026-03-29T10:15:00Z"), "UTC")).toISOString()).toBe("2026-03-30T00:00:00.000Z");
  });

  it("names the local day", () => {
    expect(localDay(h("2026-03-28T22:30:00Z"), "Europe/Helsinki")).toBe("2026-03-29");
    expect(localDay(h("2026-03-28T22:30:00Z"), "UTC")).toBe("2026-03-28");
  });
});

describe("localMidnight", () => {
  it("turns a local date into the instant its day starts", () => {
    expect(new Date(localMidnight("2024-09-01", "Europe/Helsinki")).toISOString()).toBe("2024-08-31T21:00:00.000Z");
    expect(new Date(localMidnight("2022-12-01", "Europe/Helsinki")).toISOString()).toBe("2022-11-30T22:00:00.000Z");
    expect(new Date(localMidnight("2026-03-29", "Europe/Helsinki")).toISOString()).toBe("2026-03-28T22:00:00.000Z");
    expect(new Date(localMidnight("2026-03-29", "UTC")).toISOString()).toBe("2026-03-29T00:00:00.000Z");
    expect(localDay(localMidnight("2026-10-25", "Europe/Stockholm"), "Europe/Stockholm")).toBe("2026-10-25");
  });
});
