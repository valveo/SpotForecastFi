import { createApp } from "vue";
import App from "./App.vue";
import { locale } from "./lib/i18n";
import { router } from "./router";
import "./style.css";

document.documentElement.lang = locale.value;
createApp(App).use(router).mount("#app");
