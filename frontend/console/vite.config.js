import react from "@vitejs/plugin-react";
import { defineConfig, loadEnv } from "vite";
import { resolve } from "node:path";

export default defineConfig(({ mode }) => {
  // Read only the backend's published port; keep backend secrets out of client env.
  const proxyEnv = loadEnv(mode, resolve(__dirname, "../.."), "API_PORT");
  const target = `http://127.0.0.1:${proxyEnv.API_PORT || "8000"}`;
  return {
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
          target,
          ws: true,
        },
        "/metrics": target,
      },
    },
  };
});
