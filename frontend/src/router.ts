import { createRouter, createWebHashHistory } from "vue-router";
import PricesView from "./views/PricesView.vue";

// Hash routes: the server only needs to serve index.html, also under a sub-path.
export const router = createRouter({
  history: createWebHashHistory(),
  routes: [
    { path: "/", component: PricesView },
    { path: "/accuracy", component: () => import("./views/AccuracyView.vue") },
    { path: "/production", component: () => import("./views/ProductionView.vue") },
    { path: "/status", component: () => import("./views/StatusView.vue") },
    { path: "/settings", component: () => import("./views/SettingsView.vue") },
    { path: "/:pathMatch(.*)*", redirect: "/" },
  ],
});
