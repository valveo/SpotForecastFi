// Chart colours by role (the validated reference palette), stepped separately for dark mode.
import { onBeforeUnmount, ref } from "vue";

export interface ChartTheme {
  dark: boolean;
  surface: string;
  ink: string;
  inkMuted: string;
  grid: string;
  axis: string;
  series: [string, string, string, string];
  highlight: string;
}

const LIGHT: ChartTheme = {
  dark: false,
  surface: "#ffffff",
  ink: "#191919",
  inkMuted: "#666666",
  grid: "#e7e7e7",
  axis: "#c2c2c2",
  series: ["#257de0", "#f47230", "#00b894", "#f2a600"],
  highlight: "rgba(0, 184, 148, 0.14)",
};

const DARK: ChartTheme = {
  dark: true,
  surface: "#191919",
  ink: "#efefef",
  inkMuted: "#9c9c9c",
  grid: "#303030",
  axis: "#474747",
  series: ["#338ced", "#e76624", "#00a888", "#d28e05"],
  highlight: "rgba(0, 168, 136, 0.20)",
};

const query = typeof window === "undefined" ? null : window.matchMedia("(prefers-color-scheme: dark)");

export function useChartTheme() {
  const theme = ref<ChartTheme>(query?.matches ? DARK : LIGHT);
  const update = (e: MediaQueryListEvent) => (theme.value = e.matches ? DARK : LIGHT);
  query?.addEventListener("change", update);
  onBeforeUnmount(() => query?.removeEventListener("change", update));
  return theme;
}

/** Shared axis, grid and tooltip styling: recessive chrome, ink for text. */
export function baseOption(th: ChartTheme) {
  return {
    backgroundColor: "transparent",
    textStyle: { fontFamily: 'system-ui, -apple-system, "Segoe UI", sans-serif', color: th.inkMuted },
    grid: { left: 8, right: 16, top: 28, bottom: 8, containLabel: true },
    tooltip: {
      trigger: "axis",
      backgroundColor: th.surface,
      borderColor: th.axis,
      textStyle: { color: th.ink, fontSize: 13 },
      axisPointer: { type: "line", lineStyle: { color: th.axis } },
    },
    legend: { show: false },
  };
}

export function timeAxis(th: ChartTheme, formatter: (v: number) => string) {
  return {
    type: "time",
    axisLine: { lineStyle: { color: th.axis } },
    axisTick: { show: false },
    axisLabel: { color: th.inkMuted, formatter, hideOverlap: true },
    splitLine: { show: false },
  };
}

export function valueAxis(th: ChartTheme, name: string, formatter: (v: number) => string) {
  return {
    type: "value",
    name,
    nameTextStyle: { color: th.inkMuted, align: "left" },
    axisLabel: { color: th.inkMuted, formatter },
    splitLine: { lineStyle: { color: th.grid } },
  };
}
