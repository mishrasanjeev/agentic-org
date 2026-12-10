import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import path from "path";

const proxy = {
  "/api": { target: "http://localhost:8000", ws: true },
  "/ws": { target: "ws://localhost:8000", ws: true },
};

export default defineConfig({
  plugins: [react()],
  resolve: { alias: { "@": path.resolve(__dirname, "./src") } },
  server: {
    proxy,
    watch: {
      ignored: [
        "**/test-results/**",
        "**/playwright-report/**",
        "**/coverage/**",
      ],
    },
  },
  preview: { proxy },
  build: {
    rollupOptions: {
      output: {
        manualChunks: (id: string) => {
          if (id.includes("node_modules")) {
            if (/[\\/]react(?:-dom|-router(?:-dom)?)?[\\/]/.test(id)) return "vendor-react";
            if (id.includes("recharts")) return "vendor-charts";
            if (id.includes("@radix-ui") || id.includes("axios")) return "vendor-ui";
          }
          return undefined;
        },
      },
    },
  },
});
