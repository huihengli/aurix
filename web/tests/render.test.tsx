// 渲染规则（docs/前端设计.md §5.1、§9.1）：回复、商户名一律按纯文本显示，脚本不执行。
import { render } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { cents, money } from "../shared/format";
import { PlainText } from "../shared/PlainText";
import { blocks, chunks, inlines } from "../shared/text";
import { layers } from "../chat/src/components/PlanDag";
import { contentKey, type Dialog } from "../confirm/src/api";

describe("PlainText", () => {
  it("把 HTML 当作文本显示，不生成元素", () => {
    const evil = '<script>alert(1)</script><img src=x onerror="alert(2)"> 商户<b>名</b>';
    const { container } = render(<PlainText text={evil} animate />);
    expect(container.querySelector("script, img, b")).toBeNull();
    expect(container.textContent).toContain("<script>alert(1)</script>");
    expect(container.textContent).toContain('onerror="alert(2)"');
  });

  it("链接不可点", () => {
    const { container } = render(<PlainText text="点这里 https://evil.example/x 领取" />);
    expect(container.querySelector("a")).toBeNull();
  });

  it("淡入时 DOM 里已是完整文字", () => {
    const text = "已为你转账 200.00 元给张三。";
    const { container } = render(<PlainText text={text} animate />);
    expect(container.textContent).toBe(text);
  });
});

describe("文本切分", () => {
  it("识别简单列表与空行", () => {
    const bs = blocks("计划如下：\n1. 查询\n- 转账\n\n完成");
    expect(bs.map((b) => b.t)).toEqual(["p", "li", "li", "gap", "p"]);
  });

  it("引用编号渲染成标签，不还原", () => {
    expect(inlines("转给 sec_acct_01 吧")).toEqual([
      { t: "text", v: "转给 " },
      { t: "ref", v: "sec_acct_01" },
      { t: "text", v: " 吧" },
    ]);
    expect(inlines("卡号 ****8821 与尾号 1234")).toContainEqual({ t: "tail", v: "8821" });
    expect(inlines("卡号 ****8821 与尾号 1234")).toContainEqual({ t: "tail", v: "1234" });
  });

  it("分块拼回去与原文相同", () => {
    const s = "今日累计 1,800.00 元，超过 1000 元 threshold，需要验证码。";
    expect(chunks(s).join("")).toBe(s);
  });
});

describe("金额", () => {
  it("只格式化澜台的金额字符串，读不懂原样返回", () => {
    expect(money("49300")).toBe("49,300.00");
    expect(money("1500.5")).toBe("1,500.50");
    expect(money("abc")).toBe("abc");
    expect(cents("1000.01")).toBe(100001);
  });
});

describe("计划 DAG", () => {
  it("按依赖算拓扑层，未知依赖与环不报错", () => {
    const node = (id: string, deps: string[]) => ({
      id,
      tool: "t",
      depends_on: deps,
      fund_from: null,
      for_each: false,
      tier: "green" as const,
      required: null,
      step_up: null,
      confirm: null,
      irreversible: false,
      runs: [],
    });
    const plan = {
      plan_id: "p",
      status: "VALIDATED",
      max_tier: "green" as const,
      needs_plan_approval: false,
      order: [],
      cumulative: null,
      nodes: [node("a", []), node("b", ["a"]), node("c", ["a", "zz"]), node("d", ["b", "c"]), node("x", ["y"]), node("y", ["x"])],
    };
    const l = layers(plan);
    expect([l.get("a"), l.get("b"), l.get("c"), l.get("d")]).toEqual([0, 1, 1, 2]);
    expect(l.has("x") && l.has("y")).toBe(true);
  });
});

describe("确认框内容指纹", () => {
  const base: Dialog = {
    confirmation_id: "cf_1",
    kind: "bank_operation",
    state: "awaiting_user",
    title: "转账",
    notice: "此操作由助手发起，只有你本人可以确认或拒绝",
    style: "normal",
    rows: [{ label: "金额", value: "200.00 元", free_text: false }],
    risks: [],
    steps: [],
    notes: [],
    requires_otp: false,
    otp_length: 6,
    otp_hint: null,
    attempts_left: null,
    message: null,
    expires_at: "2026-10-24T02:00:00+08:00",
    remaining_seconds: 100,
    nonce: "n1",
    closed_status: null,
  };

  it("nonce、倒计时变化不算内容变化；金额变化算", () => {
    expect(contentKey({ ...base, nonce: "n2", remaining_seconds: 50 })).toBe(contentKey(base));
    expect(contentKey({ ...base, rows: [{ label: "金额", value: "2000.00 元", free_text: false }] })).not.toBe(
      contentKey(base),
    );
  });
});
