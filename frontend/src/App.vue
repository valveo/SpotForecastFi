<script setup lang="ts">
import { computed } from "vue";
import { RouterLink, RouterView } from "vue-router";
import SegmentedControl from "./components/SegmentedControl.vue";
import { locale, setLocale, t, type Locale } from "./lib/i18n";

const lang = computed<Locale>({ get: () => locale.value, set: setLocale });
const links = computed(() => [
  { to: "/", label: t("nav.prices") },
  { to: "/accuracy", label: t("nav.accuracy") },
  { to: "/production", label: t("nav.production") },
  { to: "/status", label: t("nav.status") },
  { to: "/settings", label: t("nav.settings") },
]);
</script>

<template>
  <header>
    <div class="inner">
      <div class="brand">
        <strong>SpotForecastFi</strong>
        <span class="muted small">{{ t("app.tagline") }}</span>
      </div>
      <nav>
        <RouterLink v-for="l in links" :key="l.to" :to="l.to">{{ l.label }}</RouterLink>
      </nav>
      <SegmentedControl
        v-model="lang"
        label="Kieli / Language"
        :options="[
          { value: 'fi', label: 'FI' },
          { value: 'en', label: 'EN' },
        ]"
      />
    </div>
  </header>
  <main>
    <RouterView />
  </main>
  <footer class="muted small">
    <a href="docs">API</a> ·
    <a href="https://github.com/valveo/SpotForecastFi" rel="noopener">GitHub</a> · Apache-2.0
  </footer>
</template>

<style scoped>
header {
  background: var(--surface);
  border-bottom: 1px solid var(--border);
  position: sticky;
  top: 0;
  z-index: 10;
}
.inner,
main,
footer {
  max-width: 1160px;
  margin: 0 auto;
  padding: 0 16px;
}
.inner {
  display: flex;
  align-items: center;
  gap: 8px 20px;
  flex-wrap: wrap;
  padding-top: 10px;
  padding-bottom: 10px;
}
.brand {
  display: flex;
  flex-direction: column;
  line-height: 1.2;
}
nav {
  display: flex;
  gap: 2px;
  flex: 1;
  flex-wrap: wrap;
}
nav a {
  color: var(--ink);
  text-decoration: none;
  padding: 6px 10px;
  border-radius: 8px;
}
nav a:hover {
  background: var(--accent-wash);
}
nav a.router-link-exact-active {
  background: var(--accent-wash);
  font-weight: 600;
}
main {
  padding-top: 20px;
  padding-bottom: 24px;
}
footer {
  padding-bottom: 24px;
}
</style>
