// Installation settings shared by every view: the site's time zone (days and all
// displayed times follow it; the API itself speaks UTC) and the dated VAT rates.
import { ref, shallowRef } from "vue";
import { api } from "./api";
import { Vat, type VatTable } from "./vat";

export interface SiteSettings {
  timezone: string;
  vat_on_negative: boolean;
}

export const DEFAULT_TZ = "Europe/Helsinki";
export const timezone = ref<string>(DEFAULT_TZ);
export const vatOnNegative = ref(true);
export const vat = shallowRef<Vat>(new Vat([]));

export function applySettings(s: SiteSettings): void {
  timezone.value = s.timezone || DEFAULT_TZ;
  vatOnNegative.value = s.vat_on_negative;
}

export function applyVat(table: VatTable): void {
  vatOnNegative.value = table.vat_on_negative;
  vat.value = new Vat(table.rates, table.vat_on_negative);
}

/** Load both; keeps the defaults if the API is not reachable. */
export async function loadSite(): Promise<void> {
  const [settings, table] = await Promise.all([
    api<SiteSettings>("api/v1/settings").catch(() => null),
    api<VatTable>("api/v1/rates/vat").catch(() => null),
  ]);
  if (settings) applySettings(settings);
  if (table) applyVat(table);
}
