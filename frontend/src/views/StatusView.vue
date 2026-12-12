<script setup lang="ts">
import { computed } from "vue";
import LoadState from "@/components/LoadState.vue";
import StateBadge from "@/components/StateBadge.vue";
import StatTile from "@/components/StatTile.vue";
import { api, type Health, type SourceStatus, type Status } from "@/lib/api";
import { age, dateTime } from "@/lib/format";
import { t } from "@/lib/i18n";
import { useData } from "@/lib/useData";

const { data, error, loading, reload } = useData(async () => {
  const [status, health] = await Promise.all([api<Status>("api/v1/status"), api<Health>("health").catch(() => null)]);
  return { status, health, now: Date.parse(status.now) };
}, [], 2);

// How old a source's last success may be before it is "late": weather runs come
// every few hours, the rest every 15-60 minutes.
function freshness(s: SourceStatus, now: number): "fresh" | "late" | "failing" {
  if (s.last_status === "failed" && (!s.last_ok || now - Date.parse(s.last_ok) > 3 * 3600e3)) return "failing";
  const limitHours = s.source.startsWith("open-meteo") ? 8 : s.source === "entsoe:A80" ? 3 : 2;
  if (!s.last_ok || now - Date.parse(s.last_ok) > limitHours * 3600e3) return "late";
  return "fresh";
}

const NAMES: Record<string, string> = {
  "entsoe:A44": "ENTSO-E · day-ahead prices",
  "entsoe:A80": "ENTSO-E · outages",
  fingrid: "Fingrid",
  elering: "Elering · prices",
};
const sourceName = (s: string) => NAMES[s] ?? s.replace(/^open-meteo:/, "Open-Meteo · ");

const sources = computed(() =>
  (data.value?.status.sources ?? []).map((s) => ({ ...s, fresh: freshness(s, data.value?.now ?? Date.now()) })),
);
const health = computed(() => data.value?.health ?? null);
</script>

<template>
  <section>
    <h1>{{ t("status.title") }}</h1>
    <LoadState :loading="loading" :error="error" @retry="reload" />
    <template v-if="data">
      <div class="tiles">
        <StatTile :label="t('status.overall')" :value="health?.status === 'ok' ? t('status.ok') : t('status.degraded')">
          <div class="small"><StateBadge :state="health?.status ?? 'unavailable'" :label="health?.status ?? '–'" /></div>
        </StatTile>
        <StatTile :label="t('status.activeModel')" :value="health?.active_model ?? '–'" />
        <StatTile :label="t('status.lastForecast')" :value="age(health?.forecast_issued_at, data.now)" :sub="dateTime(health?.forecast_issued_at)" />
        <StatTile :label="t('status.pricesUntil')" :value="dateTime(health?.prices_until)" :sub="`${t('status.version')} ${data.status.version}`" />
      </div>

      <div class="card">
        <h2>{{ t("status.sources") }}</h2>
        <p v-if="!sources.length" class="muted">{{ t("status.none") }}</p>
        <div v-else class="table-wrap">
          <table>
            <thead>
              <tr>
                <th>{{ t("status.source") }}</th>
                <th>{{ t("col.state") }}</th>
                <th>{{ t("status.lastOk") }}</th>
                <th>{{ t("status.lastAttempt") }}</th>
                <th class="num">{{ t("status.failed24") }}</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="s in sources" :key="s.source">
                <td>{{ sourceName(s.source) }}</td>
                <td><StateBadge :state="s.fresh" :label="t(`status.${s.fresh}`)" /></td>
                <td>{{ dateTime(s.last_ok) }} <span class="muted small">({{ age(s.last_ok, data.now) }})</span></td>
                <td>{{ dateTime(s.last_attempt) }} <span class="muted small">{{ s.last_status }}</span></td>
                <td class="num" :class="s.failed_24h ? 'bad' : ''">{{ s.failed_24h }} / {{ s.runs_24h }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>

      <div class="grid-2">
        <div class="card">
          <h2>{{ t("status.models") }}</h2>
          <p v-if="!data.status.models.length" class="muted">{{ t("status.none") }}</p>
          <div v-else class="table-wrap">
            <table>
              <thead>
                <tr>
                  <th>{{ t("status.model") }}</th>
                  <th>{{ t("status.origin") }}</th>
                  <th>{{ t("status.servesDays") }}</th>
                  <th>{{ t("status.trainedUntil") }}</th>
                  <th>{{ t("status.installed") }}</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="m in data.status.models" :key="m.version">
                  <td>
                    {{ m.name ?? m.version }} <span class="muted small">{{ m.model_type }}</span>
                    <div v-if="m.name" class="muted small">{{ m.version }}</div>
                    <div v-if="m.active"><StateBadge state="ok" :label="t('status.active')" /></div>
                  </td>
                  <td>{{ m.origin }}</td>
                  <td>{{ m.serves_lead_days.length ? m.serves_lead_days.map((d) => `D+${d}`).join(", ") : "–" }}</td>
                  <td>{{ dateTime(m.training_cutoff) }}</td>
                  <td>{{ dateTime(m.installed_at) }}</td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>
        <div class="card">
          <h2>{{ t("status.priceData") }}</h2>
          <p v-if="!data.status.prices.length" class="muted">{{ t("status.none") }}</p>
          <table v-else>
            <thead>
              <tr>
                <th>{{ t("status.area") }}</th>
                <th>{{ t("status.source") }}</th>
                <th>{{ t("status.since") }}</th>
                <th>{{ t("status.until") }}</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="p in data.status.prices" :key="`${p.area}-${p.source}`">
                <td>{{ p.area }}</td>
                <td>{{ p.source }}</td>
                <td>{{ dateTime(p.since) }}</td>
                <td>{{ dateTime(p.until) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>

      <div class="card">
        <h2>{{ t("status.runs") }}</h2>
        <p v-if="!data.status.forecast_runs.length" class="muted">{{ t("status.none") }}</p>
        <div v-else class="table-wrap">
          <table>
            <thead>
              <tr>
                <th>{{ t("status.issued") }}</th>
                <th>{{ t("status.model") }}</th>
                <th class="num">{{ t("status.hours") }}</th>
                <th class="num">{{ t("status.degradedHours") }}</th>
                <th>{{ t("prod.from") }}</th>
                <th>{{ t("prod.to") }}</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="r in data.status.forecast_runs.slice(0, 12)" :key="`${r.issued_at}-${r.model_version}`">
                <td>{{ dateTime(r.issued_at) }}</td>
                <td>{{ r.model_version }}</td>
                <td class="num">{{ r.hours }}</td>
                <td class="num" :class="r.degraded ? 'bad' : ''">{{ r.degraded }}</td>
                <td>{{ dateTime(r.first_hour) }}</td>
                <td>{{ dateTime(r.last_hour) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </template>
  </section>
</template>
