<script setup lang="ts">
import { computed, ref } from "vue";
import ChartLegend from "@/components/ChartLegend.vue";
import EChart from "@/components/EChart.vue";
import LoadState from "@/components/LoadState.vue";
import SegmentedControl from "@/components/SegmentedControl.vue";
import StatTile from "@/components/StatTile.vue";
import { api, type Metrics } from "@/lib/api";
import { date, dayTime, num, pct, time } from "@/lib/format";
import { locale, t } from "@/lib/i18n";
import { steps, withGaps } from "@/lib/series";
import { baseOption, timeAxis, useChartTheme, valueAxis } from "@/lib/theme";
import { useData } from "@/lib/useData";

const days = ref(30);
const { data, error, loading, reload } = useData(() => api<Metrics>(`api/v1/metrics?days=${days.value}`), [days], 30);

const leads = computed(() => data.value?.leads ?? []);
const lead1 = computed(() => leads.value.find((l) => l.lead_days === 1));
const cheapest = computed(() => data.value?.cheapest ?? null);
const empty = computed(() => !!data.value && leads.value.length === 0);
const unit = computed(() => t("unit.snt"));

function versusNaive(mae: number | null, naive: number | null): { text: string; good: boolean } | null {
  if (mae === null || naive === null || naive <= 0) return null;
  const diff = (naive - mae) / naive;
  return diff >= 0
    ? { text: t("acc.beats", { pct: pct(diff) }), good: true }
    : { text: t("acc.loses", { pct: pct(-diff) }), good: false };
}

const theme = useChartTheme();
const legend = computed(() => [
  { label: t("acc.actual"), color: theme.value.series[0], kind: "line" as const },
  { label: t("acc.forecast"), color: theme.value.series[1], kind: "dashed" as const },
  { label: t("prices.legendRange"), color: theme.value.series[1], kind: "area" as const },
]);

const hourly = computed(() => data.value?.hourly ?? []);

const option = computed(() => {
  void locale.value;
  const th = theme.value;
  const [blue, orange] = th.series;
  const band = (r: (typeof hourly.value)[number]) => (r.p10 !== null && r.p90 !== null ? r.p90 - r.p10 : null);
  return {
    ...baseOption(th),
    tooltip: {
      ...baseOption(th).tooltip,
      formatter: (params: { value: [number, number] }[]) => {
        const tt = params[0]?.value[0];
        const r = hourly.value.find((x) => Date.parse(x.start) <= (tt ?? 0) && (tt ?? 0) < Date.parse(x.end));
        if (!r) return "";
        return [
          `<b>${dayTime(r.start)}–${time(r.end)}</b>`,
          `${t("acc.actual")}: ${num(r.actual)} ${unit.value}`,
          `${t("acc.forecast")}: ${num(r.p50)} (${num(r.p10)}…${num(r.p90)})`,
        ].join("<br>");
      },
    },
    xAxis: timeAxis(th, (v) => date(v)),
    yAxis: valueAxis(th, unit.value, (v) => num(v, 0)),
    series: [
      { type: "line", data: withGaps(steps(hourly.value, (r) => (band(r) !== null ? r.p10 : null))), stack: "b", symbol: "none", lineStyle: { opacity: 0 }, silent: true },
      { type: "line", data: withGaps(steps(hourly.value, band)), stack: "b", symbol: "none", lineStyle: { opacity: 0 }, areaStyle: { color: orange, opacity: 0.16 }, silent: true },
      { type: "line", data: withGaps(steps(hourly.value, (r) => r.actual)), symbol: "none", lineStyle: { width: 2, color: blue } },
      { type: "line", data: withGaps(steps(hourly.value, (r) => r.p50)), symbol: "none", lineStyle: { width: 2, color: orange, type: [6, 4] } },
    ],
  };
});

const dailyOption = computed(() => {
  void locale.value;
  const th = theme.value;
  const rows = data.value?.daily ?? [];
  return {
    ...baseOption(th),
    tooltip: {
      ...baseOption(th).tooltip,
      trigger: "item",
      formatter: (p: { dataIndex: number }) => {
        const r = rows[p.dataIndex];
        if (!r) return "";
        const lines = [`<b>${date(`${r.date}T12:00:00Z`)}</b>`, `${t("acc.mae")}: ${num(r.mae)} ${unit.value}`];
        if (r.cheapest_hit_rate !== undefined && r.cheapest_hit_rate !== null)
          lines.push(`${t("acc.hitRate")}: ${pct(r.cheapest_hit_rate)}`, `${t("acc.regret")}: ${num(r.cheapest_regret)} ${unit.value}`);
        return lines.join("<br>");
      },
    },
    xAxis: {
      type: "category",
      data: rows.map((r) => date(`${r.date}T12:00:00Z`)),
      axisLine: { lineStyle: { color: th.axis } },
      axisTick: { show: false },
      axisLabel: { color: th.inkMuted, hideOverlap: true },
    },
    yAxis: valueAxis(th, unit.value, (v) => num(v, 1)),
    series: [
      {
        type: "bar",
        data: rows.map((r) => r.mae),
        barMaxWidth: 18,
        itemStyle: { color: th.series[0], borderRadius: [4, 4, 0, 0] },
      },
    ],
  };
});
</script>

<template>
  <section>
    <div class="toolbar">
      <div>
        <h1>{{ t("acc.title") }}</h1>
        <p class="muted small">{{ t("acc.intro", { rule: t("acc.rule") }) }}</p>
      </div>
      <SegmentedControl
        v-model="days"
        :label="t('acc.period')"
        :options="[7, 30, 90].map((n) => ({ value: n, label: t('acc.days', { n }) }))"
      />
    </div>
    <LoadState :loading="loading" :error="error" @retry="reload" />
    <div v-if="empty" class="notice">{{ t("acc.empty") }}</div>

    <template v-if="data && !empty">
      <div class="tiles">
        <StatTile
          :label="`${t('acc.mae')}, ${t('acc.lead', { n: 1 })}`"
          :value="num(lead1?.mae ?? null)"
          :unit="unit"
        >
          <div v-if="lead1 && versusNaive(lead1.paired_mae ?? lead1.mae, lead1.naive_mae)" class="small" :class="versusNaive(lead1.paired_mae ?? lead1.mae, lead1.naive_mae)?.good ? 'good' : 'bad'">
            {{ versusNaive(lead1.paired_mae ?? lead1.mae, lead1.naive_mae)?.text }}
          </div>
        </StatTile>
        <StatTile :label="t('acc.coverage')" :value="pct(lead1?.p10_p90_coverage ?? null)" :sub="t('acc.coverageHint')" />
        <StatTile
          v-if="cheapest"
          :label="`${t('acc.cheapTitle', { h: cheapest.hours })}: ${t('acc.hitRate')}`"
          :value="pct(cheapest.hit_rate)"
          :sub="`${t('acc.regret')} ${num(cheapest.mean_regret)} ${unit}`"
        />
      </div>

      <div class="card">
        <h2>{{ t("acc.chart") }}</h2>
        <ChartLegend :items="legend" />
        <EChart :option="option" :label="t('acc.chart')" :height="340" />
      </div>

      <div class="grid-2">
        <div class="card">
          <h2>{{ t("acc.mae") }}</h2>
          <div class="table-wrap">
          <table>
            <thead>
              <tr>
                <th></th>
                <th class="num">{{ t("acc.mae") }}</th>
                <th class="num">{{ t("acc.naive") }}</th>
                <th class="num">{{ t("acc.bias") }}</th>
                <th class="num">{{ t("acc.coverage") }}</th>
                <th class="num">{{ t("acc.hours") }}</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="l in leads" :key="l.lead_days">
                <td class="nowrap">{{ t("acc.lead", { n: l.lead_days }) }}</td>
                <td class="num">{{ num(l.mae) }}</td>
                <td class="num">{{ num(l.naive_mae) }}</td>
                <td class="num">{{ num(l.bias) }}</td>
                <td class="num">{{ pct(l.p10_p90_coverage) }}</td>
                <td class="num">{{ l.hours }}</td>
              </tr>
            </tbody>
          </table>
          </div>
          <p class="muted small" style="margin: 8px 0 0">{{ unit }}. {{ t("acc.coverageHint") }}</p>
        </div>
        <div class="card">
          <h2>{{ t("acc.daily") }}</h2>
          <EChart :option="dailyOption" :label="t('acc.daily')" :height="220" />
          <p v-if="cheapest" class="muted small" style="margin: 8px 0 0">{{ t("acc.cheapExplain", { h: cheapest.hours }) }}</p>
        </div>
      </div>
    </template>
  </section>
</template>
