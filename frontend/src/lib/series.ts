// Turning API rows into chart series. Prices are constant within their period,
// so they are drawn as steps: a point at the start and one just before the end.

export type Point = [number, number];

export interface Interval {
  start: string;
  end: string;
}

export function steps<T extends Interval>(rows: T[], value: (r: T) => number | null | undefined): Point[][] {
  // One array per unbroken run, so gaps in the data stay visible as gaps.
  const runs: Point[][] = [];
  let current: Point[] = [];
  let lastEnd: number | null = null;
  for (const r of rows) {
    const v = value(r);
    const s = Date.parse(r.start);
    const e = Date.parse(r.end);
    if (v === null || v === undefined || !Number.isFinite(v) || (lastEnd !== null && s !== lastEnd)) {
      if (current.length) runs.push(current);
      current = [];
    }
    if (v !== null && v !== undefined && Number.isFinite(v)) {
      current.push([s, v], [e - 1, v]);
      lastEnd = e;
    } else {
      lastEnd = null;
    }
  }
  if (current.length) runs.push(current);
  return runs;
}

/** Flatten runs into one ECharts data array, with null separators so gaps are not bridged. */
export function withGaps(runs: Point[][]): (Point | [number, null])[] {
  const out: (Point | [number, null])[] = [];
  runs.forEach((run, i) => {
    if (i > 0 && run[0]) out.push([run[0][0] - 1, null]);
    out.push(...run);
  });
  return out;
}

/** Hourly points at the middle of each period, for smooth lines (production, MW). */
export function midpoints<T extends Interval>(rows: T[], value: (r: T) => number | null | undefined): [number, number | null][] {
  return rows.map((r) => {
    const v = value(r);
    return [(Date.parse(r.start) + Date.parse(r.end)) / 2, v === undefined ? null : v];
  });
}

/** The item whose period contains `t`. */
export function at<T extends Interval>(rows: T[], t: number): T | undefined {
  return rows.find((r) => Date.parse(r.start) <= t && t < Date.parse(r.end));
}

/** Time-weighted mean of the values in [from, to). */
export function meanBetween<T extends Interval>(
  rows: T[],
  value: (r: T) => number | null | undefined,
  from: number,
  to: number,
): number | null {
  let sum = 0;
  let weight = 0;
  for (const r of rows) {
    const v = value(r);
    if (v === null || v === undefined) continue;
    const s = Math.max(Date.parse(r.start), from);
    const e = Math.min(Date.parse(r.end), to);
    if (e <= s) continue;
    sum += v * (e - s);
    weight += e - s;
  }
  return weight > 0 ? sum / weight : null;
}
