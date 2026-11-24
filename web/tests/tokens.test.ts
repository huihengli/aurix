// 颜色令牌：Tailwind 遇到没定义的颜色类不报错，只是什么都不生成（背景变透明、图标看不见）。
// 已经两次踩到"确认应用里才有的颜色被聊天页拿来用"，这里挡住第三次。
import { readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";

const WEB = join(__dirname, "..");

function tokens(css: string): string[] {
  return [...readFileSync(join(WEB, css), "utf-8").matchAll(/--color-([a-z0-9-]+)\s*:/g)].map((m) => m[1]!);
}

function sources(dir: string): string[] {
  return readdirSync(join(WEB, dir), { withFileTypes: true, recursive: true })
    .filter((e) => e.isFile() && /\.tsx?$/.test(e.name))
    .map((e) => join(e.parentPath, e.name));
}

describe("颜色令牌", () => {
  it("只在确认应用里定义的颜色，聊天页与共用组件不得使用", () => {
    const shared = new Set(tokens("shared/tokens.css"));
    const confirmOnly = tokens("confirm/src/styles.css").filter((t) => !shared.has(t));
    expect(confirmOnly.length).toBeGreaterThan(0);
    const used = new RegExp(`\\b(?:bg|text|border|ring|fill|stroke|from|to|via|outline|shadow)-(?:${confirmOnly.join("|")})(?![\\w-])`);
    const bad = [...sources("chat/src"), ...sources("shared")].flatMap((f) => {
      const hit = used.exec(readFileSync(f, "utf-8"));
      return hit ? [`${f}: ${hit[0]}`] : [];
    });
    expect(bad).toEqual([]);
  });

  it("弹窗外框用到的确认窗口颜色在共用令牌里", () => {
    expect(tokens("shared/tokens.css")).toEqual(expect.arrayContaining(["paper", "amber"]));
  });
});
