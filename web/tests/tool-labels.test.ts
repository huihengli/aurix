// 工具名 → 中文显示名（web/chat/src/tools.ts）：卡片、计划节点、详情里都不能出现裸工具名。
// 新增本地工具时容易忘记登记，结果卡上就会出现 "已生效 · income_create" 这种东西。
import { describe, expect, it } from "vitest";
import { toolLabel } from "../chat/src/tools";

/** Aurix 本地工具（不进澜台工具表，也就没有银行侧的 description 兜底） */
const LOCAL_TOOLS = [
  "reserve_list",
  "reserve_create",
  "reserve_release",
  "remember_relation",
  "remember_preference",
  "forget_memory",
  "schedule_create",
  "income_create",
  "aa_track",
  "trigger_list",
  "trigger_cancel",
  "savings_list",
  "savings_create",
  "savings_adjust",
  "savings_cancel",
];

describe("工具显示名", () => {
  it("每月固定收入有自己的名字，不在卡片上暴露 income_create", () => {
    expect(toolLabel("income_create")).toBe("创建收入");
  });

  it("自动存钱的三个写工具各有名字，结果卡上不出现 savings_create", () => {
    expect(toolLabel("savings_create")).toBe("创建存钱计划");
    expect(toolLabel("savings_adjust")).toBe("调整存钱计划");
    expect(toolLabel("savings_cancel")).toBe("停用存钱计划");
  });

  it("本地工具都有中文显示名，不会原样露出工具名", () => {
    expect(LOCAL_TOOLS.filter((tool) => toolLabel(tool) === tool)).toEqual([]);
  });

  it("未知工具原样返回，渲染层不会因此崩掉", () => {
    expect(toolLabel("prepare_transfer")).toBe("转账");
    expect(toolLabel("some_future_tool")).toBe("some_future_tool");
    expect(toolLabel("income_anything_new")).toBe("固定收入"); // 前缀兜底
    expect(toolLabel("savings_anything_new")).toBe("存钱计划"); // 前缀兜底
  });
});
