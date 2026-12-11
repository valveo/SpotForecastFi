<script setup lang="ts">
import { computed } from "vue";
import ChartLegend from "@/components/ChartLegend.vue";
import EChart from "@/components/EChart.vue";
import LoadState from "@/components/LoadState.vue";
import StateBadge from "@/components/StateBadge.vue";
import { api, type Outage, type Production, type ProductionItem } from "@/lib/api";
import { dateTime, dayTime, num, time } from "@/lib/format";
import { locale, t, type MessageKey } from "@/lib/i18n";
import { midpoints } from "@/lib/series";
import { baseOption, timeAxis, useChartTheme, valueAxis } from "@/lib/theme";
import { useData } from "@/lib/useData";

const { data, error, loading, reload } = useData(async () => {
  const [production, outages] = await Promise.all([
    api<Production>("api/v1/production/forecast?hours=72&past_hours=24"),
    api<{ outages: Outage[] }>("api/v1/outages?days=14"),
  ]);
  return { production: production.production, outages: outages.outages, now: Date.parse(production.now) };
});

const rows = computed(() => data.value?.production ?? []);
const hasData = computed(() =>
  rows.value.some((r) => r.wind_forecast !== null || r.consumption_forecast !== null || r.wind_actual !== null),
);
const theme = useChartTheme();

type Field = keyof Omit<ProductionItem, "start" | "end">;
interface Line {
  field: Field;
  label: MessageKey;
  color: number;
  kind: "line" | "dashed" | "dotted";
}

function chart(lines: Line[]) {
  const th = theme.value;
  return {
    ...baseOption(th),
    tooltip: {
      ...baseOption(th).tooltip,
      valueFormatter: (v: number | null) => (v === null || v === undefined ? "–" : `${num(v, 0)} MW`),
    },
    xAxis: timeAxis(th, (v) => dayTime(v)),
    // MW are rarely negative; do not let small noise below zero stretch the axis.
    yAxis: { ...valueAxis(th, "MW", (v) => num(v, 0)), min: (e: { min: number }) => (e.min < -100 ? e.min : 0) },
    series: lines.map((l, i) => ({
      type: "line",
      name: t(l.label),
      data: midpoints(rows.value, (r) => r[l.field]),
      symbol: "none",
      connectNulls: false,
      lineStyle: { width: 2, color: th.series[l.color], type: l.kind === "dashed" ? [6, 4] : l.kind === "dotted" ? [2, 3] : "solid" },
      itemStyle: { color: th.series[l.color] },
      markLine:
        i === 0 && data.value
          ? { symbol: "none", silent: true, data: [{ xAxis: data.value.now }], lineStyle: { color: th.inkMuted, type: "solid", width: 1 }, label: { formatter: t("prices.now"), color: th.inkMuted } }
          : undefined,
    })),
  };
}

const mixLines: Line[] = [
  { field: "consumption_actual", label: "prod.consumptionActual", color: 1, kind: "line" },
  { field: "consumption_forecast", label: "prod.consumption", color: 1, kind: "dashed" },
  { field: "wind_actual", label: "prod.windActual", color: 0, kind: "line" },
  { field: "wind_forecast", label: "prod.wind", color: 0, kind: "dashed" },
  { field: "solar_forecast", label: "prod.solar", color: 2, kind: "dashed" },
];
const netLines: Line[] = [
  { field: "net_load_forecast", label: "prod.netLoad", color: 0, kind: "dashed" },
  { field: "nuclear_unavailable", label: "prod.nuclear", color: 1, kind: "line" },
];

const legendOf = (lines: Line[]) =>
  lines.map((l) => ({ label: t(l.label), color: theme.value.series[l.color] ?? "#888", kind: l.kind }));

const mixOption = computed(() => (void locale.value, chart(mixLines)));
const netOption = computed(() => (void locale.value, chart(netLines)));

function kind(o: Outage): string {
  if (o.kind === "planned") return t("prod.planned");
  if (o.kind === "forced") return t("prod.forced");
  return o.kind ?? "–";
}
</script>

<template>
  <section>
    <h1>{{ t("prod.title") }}</h1>
    <p class="muted small">{{ t("prod.intro") }}</p>
    <LoadState :loading="loading" :error="error" @retry="reload" />
    <div v-if="data && !hasData" class="notice">{{ t("prod.empty") }}</div>

    <template v-if="data && hasData">
      <div class="card">
        <h2>{{ t("prod.mixChart") }}</h2>
        <ChartLegend :items="legendOf(mixLines)" />
        <EChart :option="mixOption" :label="t('prod.mixChart')" :height="320" />
      </div>
      <div class="card">
        <h2>{{ t("prod.netChart") }}</h2>
        <ChartLegend :items="legendOf(netLines)" />
        <EChart :option="netOption" :label="t('prod.netChart')" :height="260" />
      </div>
    </template>

    <div v-if="data" class="card">
      <h2>{{ t("prod.outages") }}</h2>
      <p v-if="!data.outages.length" class="muted">{{ t("prod.noOutages") }}</p>
      <div v-else class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>{{ t("prod.unit") }}</th>
              <th>{{ t("prod.kind") }}</th>
              <th>{{ t("prod.from") }}</th>
              <th>{{ t("prod.to") }}</th>
              <th class="num">{{ t("prod.unavailable") }}</th>
              <th>{{ t("prod.reason") }}</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="o in data.outages" :key="`${o.unit_name}-${o.start}-${o.revision}`">
              <td>
                {{ o.unit_name ?? "–" }} <span class="muted small">{{ o.type }}</span>
                <div v-if="o.ongoing"><StateBadge state="degraded" :label="t('prod.ongoing')" /></div>
              </td>
              <td>{{ kind(o) }}</td>
              <td>{{ dateTime(o.start) }}</td>
              <td>{{ dateTime(o.end) }}</td>
              <td class="num">{{ num(o.unavailable_mw, 0) }} / {{ num(o.nominal_mw, 0) }} MW</td>
              <td class="small">{{ o.reason ?? "" }}</td>
            </tr>
          </tbody>
        </table>
      </div>
      <p class="muted small" style="margin: 8px 0 0">ENTSO-E Transparency Platform · {{ time(data.now) }}</p>
    </div>
  </section>
</template>
