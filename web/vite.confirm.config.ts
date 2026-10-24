// 确认应用（授权接入 + 确认窗口）：由确认执行器（http://127.0.0.1:8200/ui/app/）提供。只连执行器。
//
// 同样只有一个入口：产物构建进执行器的 `static/`，没有第二个源。改样式后
// `npm run watch:confirm`（持续重建）或 `npm run build:confirm`，再刷新浏览器即可。
import { fileURLToPath } from "node:url";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";
import { defineConfig } from "vite";

const here = (p: string) => fileURLToPath(new URL(p, import.meta.url));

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
});
