// 聊天应用：由运行时（http://localhost:8100）提供。只连运行时，不连执行器。
//
// 只有这一个入口：前端产物直接构建进运行时的 `static/`，没有第二个源（不再有 Vite 开发服务器）。
// 改代码后 `npm run watch:chat`（持续重建）或 `npm run build:chat`，再刷新浏览器即可。
import { fileURLToPath } from "node:url";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";
import { defineConfig } from "vite";

const here = (p: string) => fileURLToPath(new URL(p, import.meta.url));

export default defineConfig({
  root: here("./chat"),
  base: "/",
  plugins: [react(), tailwindcss()],
  resolve: { alias: { "@shared": here("./shared") } },
  define: {
    // 聊天页只链接到执行器根地址（执行器重定向到确认页），源码里不出现确认页路径
    __EXECUTOR_URL__: JSON.stringify(process.env.AURIX_EXECUTOR_URL ?? "http://127.0.0.1:8200/"),
  },
  build: {
    outDir: here("../src/aurix_agent/runtime/static"),
    emptyOutDir: true,
    sourcemap: false,
    chunkSizeWarningLimit: 800, // 本机服务提供，不走公网，不必为体积拆包
  },
});
