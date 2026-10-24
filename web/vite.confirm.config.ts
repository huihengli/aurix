// 确认应用（授权接入 + 确认窗口）：由确认执行器（http://127.0.0.1:8200/ui/app/）提供。只连执行器。
import { fileURLToPath } from "node:url";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";
import { defineConfig } from "vite";

const here = (p: string) => fileURLToPath(new URL(p, import.meta.url));
const EXECUTOR = process.env.AURIX_EXECUTOR_URL ?? "http://127.0.0.1:8200";

export default defineConfig({
  root: here("./confirm"),
  base: "/ui/app/",
  plugins: [react(), tailwindcss()],
  resolve: { alias: { "@shared": here("./shared") } },
  build: {
    outDir: here("../src/aurix_executor/static"),
    emptyOutDir: true,
    sourcemap: false,
  },
  // 开发期：主机名与演示一致（127.0.0.1），与聊天页的 localhost 分属不同的站
  server: {
    host: "127.0.0.1",
    port: 5174,
    strictPort: true,
    proxy: { "/ui/": { target: EXECUTOR, changeOrigin: true } },
  },
});
