import { fileURLToPath, URL } from "node:url";
import vue from "@vitejs/plugin-vue";
import { defineConfig } from "vitest/config";

// The API serves the built app from spotforecast/web/ui. Relative paths and hash
// routes keep it working behind a reverse proxy under a sub-path.
const api = process.env.SPOTFORECAST_API ?? "http://127.0.0.1:8000";

export default defineConfig({
  base: "./",
  plugins: [vue()],
  resolve: { alias: { "@": fileURLToPath(new URL("./src", import.meta.url)) } },
  build: {
    outDir: "../spotforecast/web/ui",
    emptyOutDir: true,
    chunkSizeWarningLimit: 900,
  },
  server: {
    proxy: { "/api": api, "/health": api },
  },
  test: { environment: "node" },
});
