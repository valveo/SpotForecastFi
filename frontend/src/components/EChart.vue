<script setup lang="ts">
// A thin ECharts wrapper: only the chart parts we use are bundled.
import { BarChart, LineChart } from "echarts/charts";
import { GridComponent, MarkAreaComponent, MarkLineComponent, TooltipComponent } from "echarts/components";
import { init, use, type ECharts } from "echarts/core";
import { CanvasRenderer } from "echarts/renderers";
import { onBeforeUnmount, onMounted, ref, watch } from "vue";

use([LineChart, BarChart, GridComponent, TooltipComponent, MarkAreaComponent, MarkLineComponent, CanvasRenderer]);

const props = withDefaults(defineProps<{ option: Record<string, unknown>; height?: number; label: string }>(), {
  height: 360,
});

const el = ref<HTMLDivElement>();
let chart: ECharts | null = null;
let observer: ResizeObserver | null = null;

onMounted(() => {
  if (!el.value) return;
  chart = init(el.value);
  chart.setOption(props.option, true);
  observer = new ResizeObserver(() => chart?.resize());
  observer.observe(el.value);
});

watch(
  () => props.option,
  (o) => chart?.setOption(o, true),
  { deep: false },
);

onBeforeUnmount(() => {
  observer?.disconnect();
  chart?.dispose();
});
</script>

<template>
  <div ref="el" class="chart" role="img" :aria-label="label" :style="{ height: `${height}px` }"></div>
</template>

<style scoped>
.chart {
  width: 100%;
}
</style>
