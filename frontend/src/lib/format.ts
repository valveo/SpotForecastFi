import { locale } from "./i18n";

export const TZ = "Europe/Helsinki";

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
  const key = tag() + JSON.stringify(opts);
  let f = cache.get(key);
  if (!f) {
    f = new Intl.DateTimeFormat(tag(), { timeZone: TZ, ...opts });
    cache.set(key, f);
  }
  return f;
}

const toDate = (v: string | number | Date) => (v instanceof Date ? v : new Date(v));

/** "ti 14.00" style: weekday and time in Finnish time. */
export function dayTime(v: string | number | Date): string {
  return dtf({ weekday: "short", hour: "2-digit", minute: "2-digit" }).format(toDate(v));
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

/** The Finnish calendar day of a timestamp, as YYYY-MM-DD. */
export function finnishDay(v: string | number | Date): string {
  const parts = new Intl.DateTimeFormat("en-CA", { timeZone: TZ, year: "numeric", month: "2-digit", day: "2-digit" }).format(
    toDate(v),
  );
  return parts;
}
