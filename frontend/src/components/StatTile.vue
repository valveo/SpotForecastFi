<script setup lang="ts">
defineProps<{ label: string; value: string; unit?: string; sub?: string }>();
</script>

<template>
  <div class="tile">
    <div class="label">{{ label }}</div>
    <div class="value">{{ value }}<span v-if="unit && value !== '–'" class="unit">{{ unit }}</span></div>
    <div v-if="sub" class="sub"><slot name="sub">{{ sub }}</slot></div>
    <slot />
  </div>
</template>

<style scoped>
.tile {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 12px;
  padding: 12px 14px;
  min-width: 0;
}
.label {
  color: var(--ink-muted);
  font-size: 13px;
}
.value {
  font-size: 26px;
  font-weight: 600;
  margin-top: 2px;
  line-height: 1.2;
}
.unit {
  margin-left: 4px;
  font-size: 14px;
  font-weight: 400;
  color: var(--ink-muted);
}
.sub {
  color: var(--ink-muted);
  font-size: 13px;
  margin-top: 4px;
}
</style>
