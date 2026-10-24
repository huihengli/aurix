import { fileURLToPath } from "node:url";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

const here = (p: string) => fileURLToPath(new URL(p, import.meta.url));

export default defineConfig({
  plugins: [react()],
  resolve: { alias: { "@shared": here("./shared") } },
  define: {
    __EXECUTOR_URL__: JSON.stringify("http://127.0.0.1:8200/"),
    __CHAT_ORIGIN__: JSON.stringify("http://localhost:8100"),
  },
  test: { environment: "jsdom", include: ["tests/**/*.test.ts?(x)"] },
});
