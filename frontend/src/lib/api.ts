// Types for the SpotForecastFi API (see /docs on the server) and a small fetch helper.

export type PriceState = "confirmed" | "forecast" | "stale" | "degraded" | "unavailable";
export type PriceMode = "spot" | "total";

export interface Breakdown {
  spot: number;
  margin: number;
  transfer: number;
  electricity_tax: number;
  total_net: number;
  vat: number;
  total_gross: number;
  low_gross: number | null;
  high_gross: number | null;
  profile_version: number;
}

export interface TimelineItem {
  start: string;
  end: string;
  price_eur_mwh: number | null;
  price_snt_kwh: number | null;
  low_snt_kwh: number | null;
  high_snt_kwh: number | null;
  state: PriceState;
  source?: string;
  model_version?: string;
  issued_at?: string;
  total?: Breakdown | null;
}

export interface ProfileInfo {
  id: number;
  version: number;
  complete: boolean;
  missing: string[];
}

export interface Timeline {
  area: string;
  unit: string;
  price_mode: PriceMode;
  tariff_profile: ProfileInfo | null;
  timeline: TimelineItem[];
  /** With day_ahead=true: the lead-1 forecast for confirmed hours (no `state`). */
  day_ahead_forecast?: Omit<TimelineItem, "state">[];
}

export interface CheapPeriod {
  start: string;
  end: string;
  mean_price_snt_kwh: number;
  mean_price_eur_mwh: number | null;
  state: "confirmed" | "forecast";
}

export interface CheapPeriods {
  hours: number;
  within_hours: number;
  price_mode: PriceMode;
  periods: CheapPeriod[];
}

export interface Health {
  status: "ok" | "degraded";
  version: string;
  now: string;
  active_model: string | null;
  forecast_issued_at: string | null;
  prices_until: string | null;
  prices_received_at: string | null;
  weather_available_at: string | null;
  fingrid_retrieved_at: string | null;
}

export interface LeadMetrics {
  lead_days: number;
  hours: number;
  days: number;
  mae: number | null;
  rmse: number | null;
  bias: number | null;
  p10_p90_coverage: number | null;
  naive_mae: number | null;
  paired_hours?: number;
  paired_mae?: number | null; // model MAE on the hours the naive reference has
}

export interface Metrics {
  days: number;
  since: string;
  until: string;
  decision_rule: string;
  unit: string;
  leads: LeadMetrics[];
  cheapest: {
    hours: number;
    lead_days: number;
    days: number;
    mean_regret: number | null;
    hit_rate: number | null;
  } | null;
  daily: { date: string; hours: number; mae: number | null; cheapest_regret?: number | null; cheapest_hit_rate?: number | null }[];
  hourly: { start: string; end: string; actual: number | null; p10: number | null; p50: number | null; p90: number | null; model_version: string }[];
}

export interface ProductionItem {
  start: string;
  end: string;
  wind_forecast: number | null;
  solar_forecast: number | null;
  consumption_forecast: number | null;
  wind_actual: number | null;
  consumption_actual: number | null;
  net_load_forecast: number | null;
  nuclear_unavailable: number | null;
}

export interface Production {
  unit: string;
  now: string;
  source: string;
  production: ProductionItem[];
}

export interface Outage {
  unit_name: string | null;
  type: string | null;
  kind: string | null;
  start: string;
  end: string;
  nominal_mw: number | null;
  min_available_mw: number | null;
  unavailable_mw: number | null;
  ongoing: boolean;
  reason: string | null;
  revision: number;
  published_at: string;
}

export interface SourceStatus {
  source: string;
  last_status: "ok" | "partial" | "failed";
  last_attempt: string | null;
  last_ok: string | null;
  last_available: string | null;
  runs_24h: number;
  failed_24h: number;
}

export interface ModelInfo {
  version: string;
  origin: "release" | "local";
  model_type: string;
  training_cutoff: string;
  feature_schema: string;
  metrics: Record<string, unknown>;
  active: boolean;
  installed_at: string;
  name: string | null;
  accepted_offsets: number[] | null;
  validation_coverage: Record<string, number> | null;
  serves_lead_days: number[];
}

export interface Status {
  now: string;
  version: string;
  sources: SourceStatus[];
  prices: { area: string; source: string; since: string; until: string; received_at: string }[];
  models: ModelInfo[];
  forecast_runs: { issued_at: string; model_version: string; hours: number; degraded: number; unavailable: number; first_hour: string; last_hour: string }[];
}

export interface TransferRule {
  name: string;
  price: number | null;
  start: string;
  end: string;
  days: string[];
  months: number[];
}

export interface TariffInput {
  margin_snt_kwh: number | null;
  electricity_tax_snt_kwh: number | null;
  transfer_default_snt_kwh: number | null;
  /** Deprecated: VAT comes from /api/v1/rates/vat. */
  vat_rate?: number | null;
  transfer_rules: TransferRule[];
  includes_vat: { margin: boolean; electricity_tax: boolean; transfer: boolean };
}

export interface TariffProfile {
  profile: TariffInput | null;
  id?: number;
  version?: number;
  valid_from?: string;
  complete: boolean;
  missing: string[];
  versions: number;
}

export class ApiError extends Error {
  constructor(
    public status: number,
    message: string,
  ) {
    super(message);
  }
}

/** FastAPI error bodies: {detail: string} or {detail: [{loc, msg}]}. */
export function errorText(body: unknown, fallback: string): string {
  const detail = (body as { detail?: unknown } | null)?.detail;
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    return detail
      .map((d: { loc?: unknown[]; msg?: string }) => `${(d.loc ?? []).slice(1).join(".")}: ${d.msg ?? ""}`)
      .join("\n");
  }
  return fallback;
}

// Relative URLs, so the app also works under a sub-path behind a proxy.
export async function api<T>(path: string, init?: RequestInit): Promise<T> {
  const r = await fetch(path.replace(/^\//, ""), init);
  const body: unknown = await r.json().catch(() => null);
  if (!r.ok) throw new ApiError(r.status, errorText(body, `${r.status} ${r.statusText}`));
  return body as T;
}
