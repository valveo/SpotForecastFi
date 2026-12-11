<script setup lang="ts">
import { t } from "@/lib/i18n";
defineProps<{ loading: boolean; error: string | null }>();
defineEmits<{ retry: [] }>();
</script>

<template>
  <div v-if="error" class="notice error" role="alert">
    {{ t("app.loadError") }}: {{ error }}
    <button type="button" @click="$emit('retry')">{{ t("app.retry") }}</button>
  </div>
  <div v-else-if="loading" class="notice" aria-live="polite">{{ t("app.loading") }}</div>
</template>
