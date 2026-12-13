<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from "vue";
import ChartLegend from "@/components/ChartLegend.vue";
import EChart from "@/components/EChart.vue";
import LoadState from "@/components/LoadState.vue";
import SegmentedControl from "@/components/SegmentedControl.vue";
import StateBadge from "@/components/StateBadge.vue";
import StatTile from "@/components/StatTile.vue";
import { type Block, splitHorizon } from "@/lib/blocks";
import { api, type CheapPeriod, type CheapPeriods, type Health, type PriceMode, type Timeline, type TimelineItem } from "@/lib/api";
import { age, dayTime, nextLocalMidnight, num, time, weekdayDate } from "@/lib/format";
import { timezone, vat, vatOnNegative } from "@/lib/site";
import { locale, t } from "@/lib/i18n";
import { at, meanBetween, steps, withGaps } from "@/lib/series";
import { baseOption, timeAxis, useChartTheme, valueAxis } from "@/lib/theme";
import { useData } from "@/lib/useData";

// Enough to reach the end of D+5 local time; the data decides how far it really goes.
const HORIZON_HOURS = 144;

const mode = ref<PriceMode>(localStorage.getItem("priceMode") === "total" ? "total" : "spot");
const periodHours = ref<number>(Number(localStorage.getItem("cheapHours")) || 3);
watch(mode, (m) => localStorage.setItem("priceMode", m));
const withVat = ref(localStorage.getItem("spotVat") === "1");
watch(periodHours, (h) => localStorage.setItem("cheapHours", String(h)));
watch(withVat, (v) => localStorage.setItem("spotVat", v ? "1" : "0"));
const vatChoice = computed<"net" | "gross">({
  get: () => (withVat.value ? "gross" : "net"),
  set: (v) => (withVat.value = v === "gross"),
});

const { data, error, loading, reload } = useData(
  async () => {
    const q = mode.value === "total" ? "&price_mode=total" : "";
    const [timeline, cheap, health] = await Promise.all([
      api<Timeline>(`api/v1/timeline?hours=${HORIZON_HOURS}&past_hours=24&day_ahead=true${q}`),
      api<CheapPeriods>(`api/v1/cheap-periods?hours=${periodHours.value}&within=48&count=3${q}`),
      api<Health>("health").catch(() => null),
    ]);
    return { timeline, cheap, health, loadedAt: Date.now() };
  },
  [mode, periodHours],
);

const items = computed(() => data.value?.timeline.timeline ?? []);
const total = computed(() => mode.value === "total");

// Spot price with VAT: the dated VAT rate in force at each period's start
// (GET /api/v1/rates/vat), and the site setting for negative prices.
function spot(v: number | null, start: string): number | null {
  if (!withVat.value) return v;
  return vat.value.apply(v, Date.parse(start));
}

function mid(p: TimelineItem): number | null {
  if (!total.value) return spot(p.price_snt_kwh, p.start);
  return p.total ? p.total.total_gross : null;
}
function low(p: TimelineItem): number | null {
  return total.value ? (p.total?.low_gross ?? null) : spot(p.low_snt_kwh, p.start);
}
function high(p: TimelineItem): number | null {
  return total.value ? (p.total?.high_gross ?? null) : spot(p.high_snt_kwh, p.start);
}
function periodMean(p: CheapPeriod): number | null {
  return total.value ? p.mean_price_snt_kwh : spot(p.mean_price_snt_kwh, p.start);
}

// A ticking clock: the data reloads only every few minutes, but the current
// 15-minute slot must change on time.
const clock = ref(Date.now());
let clockTimer: number | undefined;
onMounted(() => {
  clockTimer = window.setInterval(() => (clock.value = Date.now()), 15000);
});
onBeforeUnmount(() => window.clearInterval(clockTimer));
const now = computed(() => Math.max(clock.value, data.value?.loadedAt ?? 0));
const current = computed(() => at(items.value, now.value));
// The next whole clock hour, as a time-weighted mean of its (15-minute) prices.
const nextHour = computed(() => {
  const start = new Date(now.value);
  start.setUTCMinutes(0, 0, 0);
  start.setUTCHours(start.getUTCHours() + 1);
  const from = start.getTime();
  const to = from + 3600e3;
  const inside = items.value.filter((p) => Date.parse(p.start) < to && Date.parse(p.end) > from);
  return {
    from,
    to,
    value: meanBetween(items.value, mid, from, to),
    state: inside.find((p) => p.state !== "confirmed")?.state ?? inside[0]?.state,
  };
});
// D+1..D+3 hourly, D+4..D+5 as night/day/evening means (see lib/blocks.ts).
const split = computed(() => {
  void withVat.value;
  return splitHorizon(items.value, data.value?.loadedAt ?? Date.now(), timezone.value, mid, low, high);
});
const hourly = computed(() => split.value.hourly);
// For confirmed hours: the forecast available before the day-ahead auction (lead 1),
// i.e. what one saw when deciding, drawn over the confirmed price.
const earlier = computed<TimelineItem[]>(() =>
  (data.value?.timeline.day_ahead_forecast ?? []).map((p) => ({ ...p, state: "forecast" as const })),
);
const blocks = computed(() => split.value.blocks);
const PART_LABEL = { night: "blocks.night", day: "blocks.day", evening: "blocks.evening" } as const;
function blockLabel(b: Block): string {
  return `${weekdayDate(b.start)} ${t(PART_LABEL[b.part])} ${time(b.start)}–${time(b.end)}`;
}

const restOfToday = computed(() => meanBetween(items.value, mid, now.value, nextLocalMidnight(now.value)));
const vatNow = computed(() => vat.value.rateAt(now.value));
const hint = computed(() => {
  const tz = timezone.value;
  if (total.value) return t("mode.totalHint", { tz });
  if (!withVat.value) return t("mode.spotHint", { tz });
  const neg = vatOnNegative.value ? "" : ` ${t("mode.noVatOnNegative")}`;
  return t("mode.spotVatHint", { vat: num(vatNow.value, 1), tz }) + neg;
});

const profile = computed(() => data.value?.timeline.tariff_profile ?? null);
const profileNote = computed(() => {
  if (!total.value) return null;
  if (!profile.value) return t("prices.noProfile");
  if (!profile.value.complete) return t("prices.profileMissing", { fields: profile.value.missing.join(", ") });
  return null;
});

const periods = computed(() => data.value?.cheap.periods ?? []);
const health = computed(() => data.value?.health ?? null);
const unit = computed(() => t("unit.snt"));

const theme = useChartTheme();
const legend = computed(() => {
  const [blue] = theme.value.series;
  return [
    { label: t("prices.legendConfirmed"), color: blue, kind: "line" as const },
    { label: t("prices.legendForecast"), color: blue, kind: "dashed" as const },
    { label: t("prices.legendRange"), color: blue, kind: "area" as const },
    ...(blocks.value.length ? [{ label: t("blocks.legend"), color: blue, kind: "dotted" as const }] : []),
    ...(earlier.value.length ? [{ label: t("prices.legendEarlier"), color: theme.value.series[1], kind: "line" as const }] : []),
    { label: t("prices.legendCheap"), color: theme.value.series[2], kind: "area" as const },
  ];
});

type TipParam = { value: [number, number]; axisValue?: number };
function tooltip(params: TipParam[] | TipParam): string {
  const list = Array.isArray(params) ? params : [params];
  // The pointer's time; the first series' nearest point can be far off when it has no data here.
  const tt = list[0]?.axisValue ?? list[0]?.value[0];
  if (tt === undefined) return "";
  const blk = at(blocks.value, tt);
  if (blk) {
    const lines = [`<b>${blockLabel(blk)}</b> · ${t("blocks.tooltip", { n: blk.lead })}`, `${num(blk.mid)} ${unit.value}`];
    if (blk.low !== null && blk.high !== null) lines.push(`${t("blocks.range")} ${num(blk.low)}…${num(blk.high)}`);
    return lines.join("<br>");
  }
  const p = at(hourly.value, tt);
  if (!p) return "";
  const head = `<b>${dayTime(p.start)}–${time(p.end)}</b> · ${t(`state.${p.state}`)}`;
  const lines = [head, `${num(mid(p))} ${unit.value}`];
  const lo = low(p);
  const hi = high(p);
  if (lo !== null && hi !== null) lines.push(`${t("col.range")} ${num(lo)}…${num(hi)}`);
  const e = p.state === "confirmed" ? at(earlier.value, tt) : undefined;
  if (e && mid(e) !== null) {
    const elo = low(e);
    const ehi = high(e);
    const range = elo !== null && ehi !== null ? ` (${num(elo)}…${num(ehi)})` : "";
    lines.push(`${t("prices.earlier")}: ${num(mid(e))}${range}`);
    const quarter = Date.parse(p.end) - Date.parse(p.start) < 3600e3 ? ` (${t("prices.quarterVsHour")})` : "";
    lines.push(`${t("prices.diff")} ${num((mid(p) ?? 0) - (mid(e) ?? 0))}${quarter}`);
    if (e.issued_at) lines.push(`${t("prices.issued")} ${dayTime(e.issued_at)}`);
  }
  const b = p.total;
  if (total.value && b) {
    lines.push(
      `${t("col.spot")} ${num(b.spot)} · ${t("col.margin")} ${num(b.margin)} · ${t("col.transfer")} ${num(b.transfer)}`,
      `${t("col.tax")} ${num(b.electricity_tax)} · ${t("col.vat")} ${num(b.vat)}`,
    );
  }
  return lines.join("<br>");
}

const option = computed(() => {
  void locale.value;
  const th = theme.value;
  const [blue] = th.series;
  const confirmed = hourly.value.filter((p) => p.state === "confirmed");
  const forecast = hourly.value.filter((p) => p.state !== "confirmed");
  const confirmedRuns = steps(confirmed, mid);
  const forecastRuns = steps(forecast, mid);
  // Join the forecast to the last confirmed point so the line does not break.
  const lastConfirmed = confirmedRuns.at(-1)?.at(-1);
  const firstForecast = forecastRuns[0];
  if (lastConfirmed && firstForecast?.[0] && firstForecast[0][0] - lastConfirmed[0] <= 1) firstForecast.unshift(lastConfirmed);
  const lowRuns = steps(forecast, (p) => (low(p) !== null && high(p) !== null ? low(p) : null));
  const bandRuns = steps(forecast, (p) => {
    const lo = low(p);
    const hi = high(p);
    return lo !== null && hi !== null ? hi - lo : null;
  });
  const blockRuns = steps(blocks.value, (b) => b.mid);
  const blockLowRuns = steps(blocks.value, (b) => (b.low !== null && b.high !== null ? b.low : null));
  const blockBandRuns = steps(blocks.value, (b) => (b.low !== null && b.high !== null ? b.high - b.low : null));
  const firstBlock = blocks.value[0];
  const [, orange] = th.series;
  const earlierRuns = steps(earlier.value, mid);
  const earlierLowRuns = steps(earlier.value, (p) => (low(p) !== null && high(p) !== null ? low(p) : null));
  const earlierBandRuns = steps(earlier.value, (p) => {
    const lo = low(p);
    const hi = high(p);
    return lo !== null && hi !== null ? hi - lo : null;
  });
  const best = periods.value[0];
  return {
    ...baseOption(th),
    tooltip: { ...baseOption(th).tooltip, formatter: tooltip },
    xAxis: timeAxis(th, (v) => dayTime(v)),
    yAxis: valueAxis(th, unit.value, (v) => num(v, 0)),
    series: [
      { type: "line", data: withGaps(earlierLowRuns), stack: "earlierBand", stackStrategy: "all", symbol: "none", lineStyle: { opacity: 0 }, silent: true },
      {
        type: "line",
        data: withGaps(earlierBandRuns),
        stack: "earlierBand", stackStrategy: "all",
        symbol: "none",
        lineStyle: { opacity: 0 },
        areaStyle: { color: orange, opacity: 0.1 },
        silent: true,
      },
      {
        type: "line",
        name: t("prices.legendEarlier"),
        data: withGaps(earlierRuns),
        symbol: "none",
        lineStyle: { width: 1.5, color: orange, opacity: 0.9 },
        itemStyle: { color: orange },
        z: 1,
      },
      { type: "line", data: withGaps(lowRuns), stack: "band", stackStrategy: "all", symbol: "none", lineStyle: { opacity: 0 }, silent: true, connectNulls: false },
      {
        type: "line",
        data: withGaps(bandRuns),
        stack: "band", stackStrategy: "all",
        symbol: "none",
        lineStyle: { opacity: 0 },
        areaStyle: { color: blue, opacity: 0.16 },
        silent: true,
      },
      {
        type: "line",
        name: t("prices.legendConfirmed"),
        data: withGaps(confirmedRuns),
        symbol: "none",
        lineStyle: { width: 2, color: blue },
        itemStyle: { color: blue },
        markLine: {
          symbol: "none",
          silent: true,
          // The load time, not the ticking clock: redrawing every 15 s would close open tooltips.
          data: [{ xAxis: data.value?.loadedAt ?? Date.now() }],
          lineStyle: { color: th.inkMuted, type: "solid", width: 1 },
          label: { formatter: t("prices.now"), color: th.inkMuted },
        },
        markArea: best
          ? {
              silent: true,
              itemStyle: { color: th.highlight },
              label: { show: true, position: "insideTop", color: th.inkMuted, formatter: t("prices.cheapest", { h: periodHours.value }) },
              data: [[{ xAxis: Date.parse(best.start) }, { xAxis: Date.parse(best.end) }]],
            }
          : undefined,
      },
      {
        type: "line",
        name: t("prices.legendForecast"),
        data: withGaps(forecastRuns),
        symbol: "none",
        lineStyle: { width: 2, color: blue, type: [6, 4] },
        itemStyle: { color: blue },
      },
      { type: "line", data: withGaps(blockLowRuns), stack: "blockBand", stackStrategy: "all", symbol: "none", lineStyle: { opacity: 0 }, silent: true },
      {
        type: "line",
        data: withGaps(blockBandRuns),
        stack: "blockBand", stackStrategy: "all",
        symbol: "none",
        lineStyle: { opacity: 0 },
        areaStyle: { color: blue, opacity: 0.1 },
        silent: true,
      },
      {
        type: "line",
        name: t("blocks.legend"),
        data: withGaps(blockRuns),
        symbol: "none",
        lineStyle: { width: 2, color: blue, type: [2, 4] },
        itemStyle: { color: blue },
        markArea: firstBlock
          ? {
              silent: true,
              itemStyle: { color: "transparent" },
              label: { show: true, position: "insideTop", color: th.inkMuted, formatter: t("blocks.area") },
              data: [[{ xAxis: Date.parse(firstBlock.start) }, { xAxis: Date.parse(blocks.value.at(-1)!.end) }]],
            }
          : undefined,
      },
    ],
  };
});

const showTable = ref(false);
const tableRows = computed(() => hourly.value.filter((p) => Date.parse(p.end) > now.value));

const forecastSub = computed(() => {
  const h = health.value;
  if (!h) return "";
  return `${t("status.lastForecast")}: ${age(h.forecast_issued_at, now.value)} · ${h.active_model ?? "–"}`;
});
</script>

<template>
  <section>
    <div class="toolbar">
      <div>
        <h1>{{ total ? t("mode.total") : t("mode.spot") }}</h1>
        <p class="muted small">{{ hint }}</p>
      </div>
      <div class="controls">
      <SegmentedControl
        v-if="!total"
        v-model="vatChoice"
        :label="t('vat.label')"
        :options="[
          { value: 'net', label: t('vat.without') },
          { value: 'gross', label: t('vat.with') },
        ]"
      />
      <SegmentedControl
        v-model="mode"
        :label="t('mode.spot') + ' / ' + t('mode.total')"
        :options="[
          { value: 'spot', label: t('mode.spot') },
          { value: 'total', label: t('mode.total') },
        ]"
      />
      </div>
    </div>

    <LoadState :loading="loading" :error="error" @retry="reload" />
    <div v-if="profileNote" class="notice">
      {{ profileNote }} <RouterLink to="/settings">{{ t("nav.settings") }}</RouterLink>
    </div>

    <template v-if="data">
      <div class="tiles">
        <StatTile :label="t('prices.now')" :value="num(current ? mid(current) : null)" :unit="unit">
          <div v-if="current" class="small">
            <StateBadge :state="current.state" /> <span class="muted">{{ time(current.start) }}–{{ time(current.end) }}</span>
          </div>
        </StatTile>
        <StatTile :label="t('prices.nextHour')" :value="num(nextHour.value)" :unit="unit">
          <div v-if="nextHour.state" class="small">
            <StateBadge :state="nextHour.state" /> <span class="muted">{{ time(nextHour.from) }}–{{ time(nextHour.to) }}</span>
          </div>
        </StatTile>
        <StatTile :label="t('prices.today')" :value="num(restOfToday)" :unit="unit" />
        <StatTile
          :label="t('prices.cheapest', { h: periodHours })"
          :value="periods[0] ? `${dayTime(periods[0].start)}` : '–'"
          :sub="periods[0] ? `${num(periodMean(periods[0]))} ${unit} · ${t(`state.${periods[0].state}`)}` : t('prices.noPeriods')"
        />
        <StatTile :label="t('nav.status')" :value="health?.status === 'ok' ? t('status.ok') : t('status.degraded')" :sub="forecastSub">
          <div class="small"><RouterLink to="/status">{{ t("status.title") }}</RouterLink></div>
        </StatTile>
      </div>

      <div class="card">
        <ChartLegend :items="legend" />
        <EChart :option="option" :label="t('prices.chartLabel')" :height="380" />
        <p class="muted small" style="margin: 8px 0 0">{{ t("prices.note") }}</p>
      </div>

      <div class="grid-2">
        <div class="card">
          <div class="toolbar" style="margin-bottom: 8px">
            <h2 style="margin: 0">{{ t("prices.cheapestList") }}</h2>
            <SegmentedControl
              v-model="periodHours"
              :label="t('prices.periodLength')"
              :options="[1, 2, 3, 4, 6].map((h) => ({ value: h, label: `${h} h` }))"
            />
          </div>
          <p v-if="!periods.length" class="muted">{{ t("prices.noPeriods") }}</p>
          <table v-else>
            <thead>
              <tr>
                <th>{{ t("col.time") }}</th>
                <th class="num">{{ t("col.price") }}</th>
                <th>{{ t("col.state") }}</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="p in periods" :key="p.start">
                <td>{{ dayTime(p.start) }}–{{ time(p.end) }}</td>
                <td class="num">{{ num(periodMean(p)) }} {{ unit }}</td>
                <td><StateBadge :state="p.state" /></td>
              </tr>
            </tbody>
          </table>
        </div>

        <div class="card">
          <div class="toolbar" style="margin-bottom: 8px">
            <h2 style="margin: 0">{{ t("prices.table") }}</h2>
            <button type="button" :aria-expanded="showTable" @click="showTable = !showTable">
              {{ showTable ? t("prices.hideTable") : t("prices.showTable") }}
            </button>
          </div>
          <div v-if="showTable" class="table-wrap">
            <table>
              <thead>
                <tr>
                  <th>{{ t("col.time") }}</th>
                  <th v-if="total" class="num">{{ t("col.spot") }}</th>
                  <th v-if="total" class="num">{{ t("col.transfer") }}</th>
                  <th class="num">{{ total ? t("col.total") : t("col.price") }}</th>
                  <th class="num">{{ t("col.range") }}</th>
                  <th>{{ t("col.state") }}</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="p in tableRows" :key="p.start">
                  <td>{{ dayTime(p.start) }}</td>
                  <td v-if="total" class="num">{{ num(p.total?.spot) }}</td>
                  <td v-if="total" class="num">{{ num(p.total?.transfer) }}</td>
                  <td class="num">{{ num(mid(p)) }}</td>
                  <td class="num">{{ low(p) !== null ? `${num(low(p))}…${num(high(p))}` : "" }}</td>
                  <td><StateBadge :state="p.state" /></td>
                </tr>
                <tr v-for="b in blocks" :key="b.start" class="block-row">
                  <td>{{ blockLabel(b) }}</td>
                  <td v-if="total" class="num"></td>
                  <td v-if="total" class="num"></td>
                  <td class="num">{{ num(b.mid) }}</td>
                  <td class="num" :title="t('blocks.range')">{{ b.low !== null ? `${num(b.low)}…${num(b.high)}` : "" }}</td>
                  <td><StateBadge state="forecast" /> <span class="muted small">{{ t("blocks.mean") }}</span></td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>
      </div>
    </template>
  </section>
</template>

<style scoped>
.block-row td {
  font-style: italic;
}
.controls {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}
</style>
