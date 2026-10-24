// 确认应用（授权接入 + 确认窗口）：由确认执行器（http://127.0.0.1:8200/ui/app/）提供。只连执行器。
//
// 同样只有一个入口：产物构建进执行器的 `static/`，没有第二个源。改样式后
// `npm run watch:confirm`（持续重建）或 `npm run build:confirm`，再刷新浏览器即可。
import { fileURLToPath } from "node:url";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";
import { defineConfig } from "vite";

const here = (p: string) => fileURLToPath(new URL(p, import.meta.url));
// 把确认应用当弹窗嵌入的聊天页源：postMessage 只发到这里（执行器侧的白名单
// frame_ancestors 按 CHAT_HOST + RUNTIME_PORT 推，要指向同一个源）
const CHAT_ORIGIN = process.env.AURIX_CHAT_ORIGIN ?? "http://localhost:8100";

export default defineConfig({
  root: here("./confirm"),
  base: "/ui/app/",
  plugins: [react(), tailwindcss()],
  resolve: { alias: { "@shared": here("./shared") } },
  define: { __CHAT_ORIGIN__: JSON.stringify(CHAT_ORIGIN) },
  build: {
    outDir: here("../src/aurix_executor/static"),
    emptyOutDir: true,
    sourcemap: false,
  },
});
