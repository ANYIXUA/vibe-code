import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";
import { resolve } from "node:path";

export default defineConfig({
  base: "/console/",
  plugins: [react()],
  build: {
    outDir: "../../app/static/console",
    emptyOutDir: true,
    rollupOptions: {
      input: {
        main: resolve(__dirname, "index.html"),
        progress: resolve(__dirname, "progress.html"),
      },
    },
  },
  server: {
    proxy: {
      "/api": {
        target: "http://127.0.0.1:8000",
        ws: true,
      },
      "/metrics": "http://127.0.0.1:8000",
    },
  },
});
