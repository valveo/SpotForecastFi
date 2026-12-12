import { locale } from "./i18n";
import { timezone } from "./site";

function tag(): string {
  return locale.value === "fi" ? "fi-FI" : "en-GB";
}

export function num(v: number | null | undefined, digits = 2): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return "–";
  return new Intl.NumberFormat(tag(), { minimumFractionDigits: digits, maximumFractionDigits: digits }).format(v);
}

export function pct(v: number | null | undefined): string {
  if (v === null || v === undefined) return "–";
  return new Intl.NumberFormat(tag(), { style: "percent", maximumFractionDigits: 0 }).format(v);
}

const cache = new Map<string, Intl.DateTimeFormat>();
function dtf(opts: Intl.DateTimeFormatOptions): Intl.DateTimeFormat {
  const tz = timezone.value;
  const key = tag() + tz + JSON.stringify(opts);
  let f = cache.get(key);
  if (!f) {
    f = new Intl.DateTimeFormat(tag(), { timeZone: tz, ...opts });
    cache.set(key, f);
  }
  return f;
}

const toDate = (v: string | number | Date) => (v instanceof Date ? v : new Date(v));

/** "ti 14.00" style: weekday and time in Finnish time. */
export function dayTime(v: string | number | Date): string {
  return dtf({ weekday: "short", hour: "2-digit", minute: "2-digit" }).format(toDate(v));
}

/** Weekday and date, e.g. "la 13.12." */
export function weekdayDate(v: string | number | Date): string {
  return dtf({ weekday: "short", day: "numeric", month: "numeric" }).format(toDate(v));
}

export function time(v: string | number | Date): string {
  return dtf({ hour: "2-digit", minute: "2-digit" }).format(toDate(v));
}

export function dateTime(v: string | number | Date | null | undefined): string {
  if (v === null || v === undefined) return "–";
  return dtf({ day: "numeric", month: "numeric", hour: "2-digit", minute: "2-digit" }).format(toDate(v));
}

export function date(v: string | number | Date): string {
  return dtf({ weekday: "short", day: "numeric", month: "numeric" }).format(toDate(v));
}

/** Age as "5 min", "3 h", "2 d", from now. */
export function age(v: string | null | undefined, now = Date.now()): string {
  if (!v) return "–";
  const minutes = Math.max(0, Math.round((now - Date.parse(v)) / 60000));
  if (minutes < 90) return `${minutes} min`;
  const hours = Math.round(minutes / 60);
  if (hours < 48) return `${hours} h`;
  return `${Math.round(hours / 24)} d`;
}

/** The calendar day of a timestamp in the site's time zone, as YYYY-MM-DD. */
export function localDay(v: string | number | Date, tz = timezone.value): string {
  return new Intl.DateTimeFormat("en-CA", { timeZone: tz, year: "numeric", month: "2-digit", day: "2-digit" }).format(
    toDate(v),
  );
}

/** The first local midnight after t (ms) in the site's time zone; a DST day is 23 or 25 hours. */
export function nextLocalMidnight(t: number, tz = timezone.value): number {
  const today = localDay(t, tz);
  // Step by whole hours from the next full hour until the local date changes. Every
  // IANA zone in use changes date on a whole UTC hour or half hour, so check those.
  let m = Math.floor(t / 1800e3) * 1800e3 + 1800e3;
  while (localDay(m, tz) === today) m += 1800e3;
  return m;
}

function offsetMs(t: number, tz: string): number {
  const parts = new Intl.DateTimeFormat("en-US", {
    timeZone: tz,
    hourCycle: "h23",
    year: "numeric",
    month: "numeric",
    day: "numeric",
    hour: "numeric",
    minute: "numeric",
    second: "numeric",
  }).formatToParts(new Date(t));
  const get = (type: string) => Number(parts.find((p) => p.type === type)?.value ?? 0);
  return Date.UTC(get("year"), get("month") - 1, get("day"), get("hour"), get("minute"), get("second")) - t;
}

/** The instant (ms) of local midnight starting the day YYYY-MM-DD in the site's time zone. */
export function localMidnight(day: string, tz = timezone.value): number {
  return localWallTime(day, 0, tz);
}

/** The instant (ms) of local wall time `hour`:00 on `day` in `tz`. */
export function localWallTime(day: string, hour: number, tz = timezone.value): number {
  const [y, m, d] = day.split("-").map(Number) as [number, number, number];
  const wall = Date.UTC(y, m - 1, d, hour);
  let t = wall - offsetMs(wall, tz);
  t = wall - offsetMs(t, tz); // a second pass settles a DST change near that time
  return t;
}
