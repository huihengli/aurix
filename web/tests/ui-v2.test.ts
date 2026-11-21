// v2 新增的纯函数：首屏问候按银行时钟分时段；办理过程折叠行的步骤整理
import { describe, expect, it } from "vitest";
import { greeting } from "../chat/src/components/EmptyState";
import { processSteps } from "../chat/src/store";

describe("首屏问候", () => {
  it("按银行墙上时间的小时分时段，夜间单独一句", () => {
    expect(greeting(9)).toBe("上午好，今天想办点什么？");
    expect(greeting(12)).toBe("中午好，今天想办点什么？");
    expect(greeting(15)).toBe("下午好，今天想办点什么？");
    expect(greeting(20)).toBe("晚上好，今天想办点什么？");
    expect(greeting(23)).toBe("夜深了，今天想办点什么？");
    expect(greeting(2)).toBe("夜深了，今天想办点什么？");
  });

  it("没有银行时间时不猜时段", () => {
    expect(greeting(null)).toBe("你好，今天想办点什么？");
  });
});

describe("办理过程步骤", () => {
  it("跳过复述原话的 user_message，合并相邻的重复文案", () => {
    expect(
      processSteps([
        { event: "user_message", detail: "给张三转 200" },
        { event: "llm_call", detail: "" },
        { event: "llm_call", detail: "" },
        { event: "tool_call", detail: "正在查收款人" },
        { event: "reply", detail: "" },
      ]),
    ).toEqual(["正在读懂你的意思", "正在查收款人", "正在整理话术，马上发给你"]);
  });

  it("没有进度时为空（折叠行不显示）", () => {
    expect(processSteps([])).toEqual([]);
  });
});
