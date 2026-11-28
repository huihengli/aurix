// 步骤条文案：细节优先、跳过 user_message、空进度不报错（旧运行时没有 progress）
import { describe, expect, it } from "vitest";
import { currentStep, stepText } from "../chat/src/steps";

describe("处理中步骤条文案", () => {
  it("优先用运行时给的细节，没有细节才回退到事件名", () => {
    expect(stepText({ event: "tool_call", detail: "正在查你账户的可用余额" })).toBe(
      "正在查你账户的可用余额",
    );
    expect(stepText({ event: "tool_call", detail: "   " })).toBe("正在查你需要的资料");
    expect(stepText({ event: "reply", detail: "" })).toBe("正在组织语言，马上发给你");
  });

  it("当前步骤跳过 user_message：那是用户原话，不是正在做什么", () => {
    const steps = [
      { event: "user_message", detail: "收到你的消息" },
      { event: "ingress", detail: "已确认这是正常的银行请求" },
      { event: "llm_call", detail: "正在读懂你的意思" },
    ];
    expect(currentStep(steps)?.event).toBe("llm_call");
    expect(currentStep([{ event: "user_message", detail: "收到你的消息" }])).toBeNull();
    expect(currentStep([])).toBeNull();
    expect(currentStep(undefined)).toBeNull();
  });

  it("未知事件名照原样露出，便于排查", () => {
    expect(stepText({ event: "unknown_event", detail: "" })).toBe("unknown_event");
  });
});
