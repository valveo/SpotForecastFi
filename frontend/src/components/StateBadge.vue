<script setup lang="ts">
import { computed } from "vue";
import { t, type MessageKey } from "@/lib/i18n";

const props = defineProps<{ state: string; label?: string }>();
// Status colours always come with an icon and a word, never colour alone.
const look = computed(() => {
  switch (props.state) {
    case "ok":
    case "confirmed":
    case "fresh":
      return { cls: "good", icon: "●" };
    case "forecast":
      return { cls: "info", icon: "◌" };
    case "stale":
    case "late":
    case "degraded":
    case "partial":
      return { cls: "warning", icon: "▲" };
    default:
      return { cls: "critical", icon: "■" };
  }
});
const text = computed(() => props.label ?? t(`state.${props.state}` as MessageKey));
</script>

<template>
  <span class="badge" :class="look.cls"><span aria-hidden="true">{{ look.icon }}</span> {{ text }}</span>
</template>

<style scoped>
.badge {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  font-size: 12px;
  padding: 1px 8px;
  border-radius: 999px;
  border: 1px solid var(--border);
  white-space: nowrap;
}
.good span { color: var(--status-good); }
.info span { color: var(--series-1); }
.warning span { color: var(--status-warning); }
.critical span { color: var(--status-critical); }
</style>
