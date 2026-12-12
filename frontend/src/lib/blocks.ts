// Days 4-5 of the forecast as night / day / evening blocks.
//
// The forecast reaches the end of D+5 (local), but only for lead days the model
// was accepted for and hours a weather run covers. D+1..D+3 are shown hourly;
// D+4 and D+5 are less certain, so they are shown as 8-hour means in the site's
// time zone: night 00-08, day 08-16, evening 16-24 local wall time. A block that
// contains a DST change has 7 or 9 hours. A block is shown only when every
// moment of it has a value; a horizon that is missing is simply not shown.

import { localDay, localMidnight, localWallTime } from "@/lib/format";
import type { Interval } from "@/lib/series";
import { meanBetween } from "@/lib/series";

export const HOURLY_DAYS = 3;
export const PARTS = ["night", "day", "evening"] as const;
export type Part = (typeof PARTS)[number];

export interface Block {
  start: string;
  end: string;
  day: string;
  lead: number;
  part: Part;
  mid: number;
  /**
   * Mean of the hourly P10 and P90 values. Descriptive only: it is not a calibrated
   * interval for the block's mean price, and the UI labels it "mean of hourly P10/P90".
   */
  low: number | null;
  high: number | null;
}

type Value<T> = (r: T) => number | null | undefined;

function addDays(day: string, n: number): string {
  const [y, m, d] = day.split("-").map(Number) as [number, number, number];
  return new Date(Date.UTC(y, m - 1, d + n)).toISOString().slice(0, 10);
}

/** Whole days from `from` to `to`, both YYYY-MM-DD. */
export function daysBetween(from: string, to: string): number {
  return Math.round((Date.parse(`${to}T00:00:00Z`) - Date.parse(`${from}T00:00:00Z`)) / 86400e3);
}

/** The lead day of a row: 0 today, 1 tomorrow, ... in the site's time zone. */
export function leadDay(start: string | number, now: number, tz: string): number {
  return daysBetween(localDay(now, tz), localDay(start, tz));
}

/** The night/day/evening boundaries of a local day (ms): DST-aware. */
export function partBounds(day: string, tz: string): Record<Part, [number, number]> {
  // From local wall times, so a DST change at any hour shifts no boundary.
  const next = localMidnight(addDays(day, 1), tz);
  const morning = localWallTime(day, 8, tz);
  const afternoon = localWallTime(day, 16, tz);
  return { night: [localMidnight(day, tz), morning], day: [morning, afternoon], evening: [afternoon, next] };
}

/** Covered time (ms) of [from, to) by rows that have a value. */
function covered<T extends Interval>(rows: T[], value: Value<T>, from: number, to: number): number {
  let sum = 0;
  for (const r of rows) {
    const v = value(r);
    if (v === null || v === undefined || !Number.isFinite(v)) continue;
    const s = Math.max(Date.parse(r.start), from);
    const e = Math.min(Date.parse(r.end), to);
    if (e > s) sum += e - s;
  }
  return sum;
}

/**
 * Split the timeline: rows up to the end of D+`hourlyDays` stay hourly, later
 * forecast rows become blocks. Confirmed rows are never folded into blocks.
 */
export function splitHorizon<T extends Interval & { state: string }>(
  rows: T[],
  now: number,
  tz: string,
  mid: Value<T>,
  low: Value<T>,
  high: Value<T>,
  hourlyDays = HOURLY_DAYS,
): { hourly: T[]; blocks: Block[] } {
  const hourly: T[] = [];
  const late = new Map<string, T[]>();
  for (const r of rows) {
    if (r.state === "confirmed") {
      hourly.push(r);
      continue;
    }
    // A row that crosses local midnight (a site zone with a non-whole-hour offset)
    // belongs to both days: it is listed hourly if it starts on an hourly day, and
    // its part in a block day counts there too (meanBetween/covered clip it).
    const days = new Set([localDay(r.start, tz), localDay(Date.parse(r.end) - 1, tz)]);
    if (leadDay(r.start, now, tz) <= hourlyDays) hourly.push(r);
    for (const day of days) {
      if (leadDay(localMidnight(day, tz), now, tz) <= hourlyDays) continue;
      late.set(day, [...(late.get(day) ?? []), r]);
    }
  }
  const blocks: Block[] = [];
  for (const [day, dayRows] of [...late.entries()].sort(([a], [b]) => a.localeCompare(b))) {
    const bounds = partBounds(day, tz);
    for (const part of PARTS) {
      const [from, to] = bounds[part];
      if (covered(dayRows, mid, from, to) < to - from) continue;
      const m = meanBetween(dayRows, mid, from, to);
      if (m === null) continue;
      const band = (r: T) => (low(r) !== null && low(r) !== undefined && high(r) !== null && high(r) !== undefined ? 1 : null);
      const full = covered(dayRows, band, from, to) >= to - from;
      blocks.push({
        start: new Date(from).toISOString(),
        end: new Date(to).toISOString(),
        day,
        lead: leadDay(from, now, tz),
        part,
        mid: m,
        low: full ? meanBetween(dayRows, low, from, to) : null,
        high: full ? meanBetween(dayRows, high, from, to) : null,
      });
    }
  }
  return { hourly, blocks };
}
