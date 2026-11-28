// 场景预设的规矩（web/chat/src/scenarios.ts 文件头那几条）做成测试：
// 每句都只填输入框不发送、不写具体号码、每个场景都要有能点的示例。
import { describe, expect, it } from "vitest";
import { allPrompts, SCENARIOS } from "../chat/src/scenarios";

// 完整账号 / 手机号 / 卡号：写死进预设，换一个用户点进去就是办不成的请求
const FULL_NUMBER = /\d{11,}/;
const MASKED = /\*{2,}\s*\d|\d{4}\s*\d{4}/;

describe("场景预设", () => {
  it("场景 id 与标题都不重复", () => {
    expect(new Set(SCENARIOS.map((s) => s.id)).size).toBe(SCENARIOS.length);
    expect(new Set(SCENARIOS.map((s) => s.title)).size).toBe(SCENARIOS.length);
  });

  it("每个场景都有示例与更多两句以上，话术不写具体号码", () => {
    for (const s of SCENARIOS) {
      expect(s.examples.length, s.id).toBeGreaterThanOrEqual(3);
      expect(s.more.length, s.id).toBeGreaterThanOrEqual(2);
      for (const text of allPrompts(s)) {
        expect(text.trim(), s.id).not.toBe("");
        expect(text, s.id).not.toMatch(FULL_NUMBER);
        expect(text, s.id).not.toMatch(MASKED);
        // 提示词是给用户看的一句话：不带模板占位符与换行
        expect(text, s.id).not.toMatch(/[{}<>]|\n/);
      }
    }
  });

  it("攒钱测算的预设都写了能算的日期与金额", () => {
    const budget = SCENARIOS.find((s) => s.id === "budget");
    expect(budget?.title).toBe("攒钱测算");
    // 预算日历推算要"日期 + 金额"，两句都写全了；固定收入那句只写每月几号
    expect(budget?.examples[0]).toMatch(/12 月 20 号.*6000/);
    expect(budget?.examples[1]).toMatch(/12 月 10 号.*8000/);
    expect(budget?.examples[2]).toMatch(/每个月 10 号.*8000/);
    expect(budget?.maxTier).toBe("yellow");
  });
});
