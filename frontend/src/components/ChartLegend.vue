<script setup lang="ts">
export interface LegendItem {
  label: string;
  color: string;
  kind: "line" | "dashed" | "dotted" | "area" | "bar";
}
defineProps<{ items: LegendItem[] }>();
</script>

<template>
  <ul class="legend">
    <li v-for="i in items" :key="i.label">
      <svg width="22" height="12" aria-hidden="true">
        <rect v-if="i.kind === 'area' || i.kind === 'bar'" x="1" y="1" width="20" height="10" rx="2" :fill="i.color" :opacity="i.kind === 'area' ? 0.3 : 1" />
        <line v-else x1="1" y1="6" x2="21" y2="6" :stroke="i.color" stroke-width="2" :stroke-dasharray="i.kind === 'dashed' ? '5 3' : i.kind === 'dotted' ? '2 3' : undefined" />
      </svg>
      {{ i.label }}
    </li>
  </ul>
</template>

<style scoped>
.legend {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 16px;
  list-style: none;
  margin: 0 0 6px;
  padding: 0;
  color: var(--ink-muted);
  font-size: 13px;
}
.legend li {
  display: flex;
  align-items: center;
  gap: 6px;
}
</style>
