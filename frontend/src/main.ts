import { createApp } from "vue";
import App from "./App.vue";
import { locale } from "./lib/i18n";
import { router } from "./router";
import { loadSite } from "./lib/site";
import "./style.css";

document.documentElement.lang = locale.value;
createApp(App).use(router).mount("#app");
// Time zone and VAT rates: views re-render once they arrive.
void loadSite();
