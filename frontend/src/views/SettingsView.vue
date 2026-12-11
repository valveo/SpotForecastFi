<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import { api, ApiError, type TariffInput, type TariffProfile, type TransferRule } from "@/lib/api";
import { dateTime } from "@/lib/format";
import { t, type MessageKey } from "@/lib/i18n";

const DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"] as const;
const ALL_MONTHS = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12];

interface RuleRow extends Omit<TransferRule, "months"> {
  months: string;
  key: number;
}

// Number inputs: "" means not entered, which the API keeps apart from zero.
const form = ref({
  margin: "" as number | "",
  tax: "" as number | "",
  transfer: "" as number | "",
  vat: "" as number | "",
  marginVat: false,
  taxVat: false,
  transferVat: false,
});
const rules = ref<RuleRow[]>([]);
const token = ref("");
const loaded = ref<TariffProfile | null>(null);
const status = ref<{ ok: boolean; text: string } | null>(null);
const saving = ref(false);
let nextKey = 0;

const toNum = (v: number | "" | null): number | null => (v === "" || v === null || Number.isNaN(v) ? null : Number(v));
const fromNum = (v: number | null | undefined): number | "" => (v === null || v === undefined ? "" : v);

function addRule(rule?: TransferRule) {
  const r = rule ?? { name: "night", price: null, start: "22:00", end: "07:00", days: [...DAYS], months: ALL_MONTHS };
  rules.value.push({ ...r, end: r.end === "24:00" ? "00:00" : r.end, months: r.months.join(","), key: nextKey++ });
}

function show(data: TariffProfile) {
  loaded.value = data;
  const p = data.profile;
  if (!p) return;
  form.value = {
    margin: fromNum(p.margin_snt_kwh),
    tax: fromNum(p.electricity_tax_snt_kwh),
    transfer: fromNum(p.transfer_default_snt_kwh),
    vat: fromNum(p.vat_rate),
    marginVat: !!p.includes_vat.margin,
    taxVat: !!p.includes_vat.electricity_tax,
    transferVat: !!p.includes_vat.transfer,
  };
  rules.value = [];
  p.transfer_rules.forEach((r) => addRule(r));
}

function collect(): TariffInput {
  const f = form.value;
  return {
    margin_snt_kwh: toNum(f.margin),
    electricity_tax_snt_kwh: toNum(f.tax),
    transfer_default_snt_kwh: toNum(f.transfer),
    vat_rate: toNum(f.vat),
    transfer_rules: rules.value.map(({ key: _key, months, ...r }) => ({
      ...r,
      name: r.name.trim(),
      price: toNum(r.price as number | ""),
      months: months
        .split(",")
        .map((m) => m.trim())
        .filter(Boolean)
        .map(Number),
    })),
    includes_vat: { margin: f.marginVat, electricity_tax: f.taxVat, transfer: f.transferVat },
  };
}

async function save() {
  saving.value = true;
  status.value = { ok: true, text: t("settings.saving") };
  try {
    const body = await api<TariffProfile>("api/v1/tariff-profile", {
      method: "PUT",
      headers: { "Content-Type": "application/json", Authorization: `Bearer ${token.value}` },
      body: JSON.stringify(collect()),
    });
    show(body);
    status.value = { ok: true, text: t("settings.saved") };
  } catch (e) {
    status.value = { ok: false, text: e instanceof ApiError || e instanceof Error ? e.message : String(e) };
  } finally {
    saving.value = false;
  }
}

const versionText = computed(() => {
  const d = loaded.value;
  if (!d) return "";
  if (!d.profile) return t("settings.none");
  const allHistory = d.valid_from ? new Date(d.valid_from).getUTCFullYear() === 1970 : false;
  const when = allHistory ? t("settings.allHistory") : t("settings.validFrom", { t: dateTime(d.valid_from) });
  const state = d.complete ? t("settings.complete") : t("settings.missing", { fields: d.missing.join(", ") });
  return `${t("settings.version", { v: d.version ?? "–", when })} ${state}`;
});

onMounted(() => {
  api<TariffProfile>("api/v1/tariff-profile")
    .then(show)
    .catch((e: Error) => (status.value = { ok: false, text: e.message }));
});
</script>

<template>
  <section class="settings">
    <h1>{{ t("settings.title") }}</h1>
    <p class="muted">{{ t("settings.intro") }}</p>
    <form @submit.prevent="save">
      <div class="card">
        <div class="row head">
          <strong>{{ t("settings.component") }}</strong><strong>{{ t("unit.snt") }}</strong><strong>{{ t("settings.includesVat") }}</strong>
        </div>
        <div class="row">
          <label for="margin">{{ t("settings.margin") }}</label>
          <input id="margin" v-model="form.margin" type="number" step="any" />
          <label><input v-model="form.marginVat" type="checkbox" /> {{ t("settings.includesVat") }}</label>
        </div>
        <div class="row">
          <label for="tax">{{ t("settings.tax") }}</label>
          <input id="tax" v-model="form.tax" type="number" step="any" min="0" />
          <label><input v-model="form.taxVat" type="checkbox" /> {{ t("settings.includesVat") }}</label>
        </div>
        <div class="row">
          <label for="transfer">{{ t("settings.transfer") }}</label>
          <input id="transfer" v-model="form.transfer" type="number" step="any" min="0" />
          <label><input v-model="form.transferVat" type="checkbox" /> {{ t("settings.transferVat") }}</label>
        </div>
        <div class="row">
          <label for="vat">{{ t("settings.vat") }}</label>
          <input id="vat" v-model="form.vat" type="number" step="any" min="0" max="99.9" />
          <span class="muted small">{{ t("settings.vatHint") }}</span>
        </div>
      </div>

      <h2>{{ t("settings.touTitle") }}</h2>
      <p class="muted small">{{ t("settings.touHint") }}</p>
      <div class="card">
        <div class="table-wrap">
          <table v-if="rules.length">
            <thead>
              <tr>
                <th>{{ t("settings.name") }}</th>
                <th>{{ t("unit.snt") }}</th>
                <th>{{ t("settings.from") }}</th>
                <th>{{ t("settings.to") }}</th>
                <th>{{ t("settings.days") }}</th>
                <th>{{ t("settings.months") }}</th>
                <th></th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(r, i) in rules" :key="r.key">
                <td><input v-model="r.name" type="text" :aria-label="t('settings.name')" /></td>
                <td><input v-model="r.price" type="number" step="any" min="0" :aria-label="t('unit.snt')" /></td>
                <td><input v-model="r.start" type="time" step="900" :aria-label="t('settings.from')" /></td>
                <td><input v-model="r.end" type="time" step="900" :aria-label="t('settings.to')" /></td>
                <td class="days">
                  <label v-for="d in DAYS" :key="d"><input v-model="r.days" type="checkbox" :value="d" />{{ t(`day.${d}` as MessageKey) }}</label>
                </td>
                <td><input v-model="r.months" type="text" :title="t('settings.monthsHint')" :aria-label="t('settings.months')" /></td>
                <td><button type="button" :aria-label="t('settings.remove')" @click="rules.splice(i, 1)">✕</button></td>
              </tr>
            </tbody>
          </table>
        </div>
        <button type="button" @click="addRule()">{{ t("settings.add") }}</button>
      </div>

      <div class="card">
        <div class="row">
          <label for="token">{{ t("settings.token") }}</label>
          <input id="token" v-model="token" type="password" autocomplete="off" />
          <span class="muted small">{{ t("settings.tokenHint") }}</span>
        </div>
        <button class="primary" type="submit" :disabled="saving">{{ t("settings.save") }}</button>
        <span v-if="status" class="status" :class="status.ok ? 'good' : 'bad'" role="status">{{ status.text }}</span>
      </div>
      <p class="muted small">{{ versionText }}</p>
    </form>
  </section>
</template>

<style scoped>
.settings {
  max-width: 900px;
}
h2 {
  margin-top: 20px;
}
.row {
  display: grid;
  grid-template-columns: minmax(180px, 260px) 120px 1fr;
  gap: 10px;
  align-items: center;
  margin: 8px 0;
}
.row.head {
  color: var(--ink-muted);
  font-size: 13px;
}
input[type="number"],
input[type="text"],
input[type="password"],
input[type="time"] {
  padding: 4px 6px;
  border: 1px solid var(--border-strong);
  border-radius: 6px;
  background: var(--surface);
  width: 100%;
}
td.days label {
  margin-right: 6px;
  white-space: nowrap;
}
.status {
  margin-left: 12px;
  white-space: pre-line;
}
@media (max-width: 640px) {
  .row {
    grid-template-columns: 1fr;
  }
}
</style>
