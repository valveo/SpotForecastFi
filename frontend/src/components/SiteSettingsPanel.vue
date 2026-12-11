<script setup lang="ts">
// Dated VAT rates and installation settings (time zone, VAT on negative prices).
import { onMounted, ref } from "vue";
import { api } from "@/lib/api";
import { localDay, localMidnight } from "@/lib/format";
import { t } from "@/lib/i18n";
import { applySettings, applyVat, timezone, type SiteSettings } from "@/lib/site";
import type { VatTable } from "@/lib/vat";

const props = defineProps<{ token: string }>();

interface Row {
  key: number;
  day: string;
  value: number | "";
  note: string;
}

const rows = ref<Row[]>([]);
const settings = ref<SiteSettings>({ timezone: timezone.value, vat_on_negative: true });
const vatStatus = ref<{ ok: boolean; text: string } | null>(null);
const setStatus = ref<{ ok: boolean; text: string } | null>(null);
let nextKey = 0;

const zones: string[] =
  typeof Intl.supportedValuesOf === "function"
    ? Intl.supportedValuesOf("timeZone")
    : ["Europe/Helsinki", "Europe/Stockholm", "Europe/Tallinn", "UTC"];

function showVat(table: VatTable) {
  // Dates are shown and edited in the site's time zone: a rate starts at local midnight.
  rows.value = table.rates.map((r) => ({ key: nextKey++, day: localDay(r.valid_from), value: r.value, note: r.note ?? "" }));
  applyVat(table);
}

function headers() {
  return { "Content-Type": "application/json", Authorization: `Bearer ${props.token}` };
}

async function saveVat() {
  vatStatus.value = { ok: true, text: t("settings.saving") };
  try {
    const rates = rows.value.map((r) => ({
      valid_from: new Date(localMidnight(r.day)).toISOString(),
      value: r.value === "" ? null : Number(r.value),
      note: r.note.trim() || null,
    }));
    showVat(await api<VatTable>("api/v1/rates/vat", { method: "PUT", headers: headers(), body: JSON.stringify({ rates }) }));
    vatStatus.value = { ok: true, text: t("settings.saved") };
  } catch (e) {
    vatStatus.value = { ok: false, text: e instanceof Error ? e.message : String(e) };
  }
}

async function saveSettings() {
  setStatus.value = { ok: true, text: t("settings.saving") };
  try {
    const saved = await api<SiteSettings>("api/v1/settings", {
      method: "PUT",
      headers: headers(),
      body: JSON.stringify(settings.value),
    });
    settings.value = saved;
    applySettings(saved);
    showVat(await api<VatTable>("api/v1/rates/vat"));
    setStatus.value = { ok: true, text: t("settings.saved") };
  } catch (e) {
    setStatus.value = { ok: false, text: e instanceof Error ? e.message : String(e) };
  }
}

function addRow() {
  rows.value.push({ key: nextKey++, day: localDay(Date.now()), value: "", note: "" });
}

onMounted(async () => {
  try {
    const [s, table] = await Promise.all([api<SiteSettings>("api/v1/settings"), api<VatTable>("api/v1/rates/vat")]);
    settings.value = s;
    applySettings(s);
    showVat(table);
  } catch (e) {
    vatStatus.value = { ok: false, text: e instanceof Error ? e.message : String(e) };
  }
});
</script>

<template>
  <h2>{{ t("vat.title") }}</h2>
  <p class="muted small">{{ t("vat.intro", { tz: timezone }) }}</p>
  <form class="card" @submit.prevent="saveVat">
    <div class="table-wrap">
      <table>
        <thead>
          <tr>
            <th>{{ t("vat.validFrom") }}</th>
            <th>{{ t("vat.rate") }}</th>
            <th>{{ t("vat.note") }}</th>
            <th></th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="(r, i) in rows" :key="r.key">
            <td><input v-model="r.day" type="date" required :aria-label="t('vat.validFrom')" /></td>
            <td><input v-model="r.value" type="number" step="any" min="0" max="99.9" required :aria-label="t('vat.rate')" /></td>
            <td><input v-model="r.note" type="text" maxlength="200" :aria-label="t('vat.note')" /></td>
            <td><button type="button" :aria-label="t('settings.remove')" @click="rows.splice(i, 1)">✕</button></td>
          </tr>
        </tbody>
      </table>
    </div>
    <div class="actions">
      <button type="button" @click="addRow">{{ t("vat.add") }}</button>
      <button class="primary" type="submit">{{ t("vat.save") }}</button>
      <span v-if="vatStatus" :class="vatStatus.ok ? 'good' : 'bad'" class="status" role="status">{{ vatStatus.text }}</span>
    </div>
  </form>

  <h2>{{ t("site.title") }}</h2>
  <form class="card" @submit.prevent="saveSettings">
    <label class="check"><input v-model="settings.vat_on_negative" type="checkbox" /> {{ t("site.vatOnNegative") }}</label>
    <p class="muted small">{{ t("site.vatOnNegativeHint") }}</p>
    <label for="tz">{{ t("site.timezone") }}</label>
    <input id="tz" v-model="settings.timezone" list="zones" type="text" required />
    <datalist id="zones">
      <option v-for="z in zones" :key="z" :value="z" />
    </datalist>
    <p class="muted small">{{ t("site.timezoneHint") }}</p>
    <div class="actions">
      <button class="primary" type="submit">{{ t("site.save") }}</button>
      <span v-if="setStatus" :class="setStatus.ok ? 'good' : 'bad'" class="status" role="status">{{ setStatus.text }}</span>
    </div>
  </form>
</template>

<style scoped>
h2 {
  margin-top: 20px;
}
input[type="number"],
input[type="text"],
input[type="date"] {
  padding: 4px 6px;
  border: 1px solid var(--border-strong);
  border-radius: 6px;
  background: var(--surface);
  width: 100%;
}
#tz {
  max-width: 320px;
  display: block;
  margin: 4px 0;
}
.check {
  display: flex;
  gap: 8px;
  align-items: center;
}
.actions {
  display: flex;
  gap: 10px;
  align-items: center;
  margin-top: 10px;
  flex-wrap: wrap;
}
.status {
  white-space: pre-line;
}
</style>
