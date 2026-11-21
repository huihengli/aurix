// 确认框：付款账户排在金额正下方，且只出现一次（值是澜台 summary 原文，不改写）。
import { cleanup, render } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { DialogSchema } from "../confirm/src/api";
import { DialogView } from "../confirm/src/DialogView";

afterEach(cleanup);

const dialog = DialogSchema.parse({
  confirmation_id: "c1",
  kind: "bank_operation",
  state: "awaiting_user",
  title: "转账",
  notice: "此操作由助手发起，只有你本人可以确认或拒绝",
  rows: [
    { label: "收款方", value: "张三 ****3456" },
    { label: "付款账户", value: "活期账户 ****1001" },
    { label: "金额", value: "2,000.00 元" },
  ],
  risks: [],
  steps: [],
  notes: [],
  requires_otp: false,
  otp_hint: null,
  attempts_left: null,
  message: null,
  expires_at: "2026-10-12T20:10:00+01:00",
  remaining_seconds: 300,
  nonce: "n",
  closed_status: null,
});

describe("确认框付款账户", () => {
  it("在金额 hero 里显示一次，不再在要素行里重复", () => {
    const { container } = render(<DialogView dialog={dialog} onChange={() => undefined} />);
    const hero = container.querySelector(".aurix-amount-hero")?.parentElement;
    expect(hero?.textContent).toContain("活期账户 ****1001");
    const all = container.textContent ?? "";
    expect(all.split("活期账户 ****1001").length - 1).toBe(1);
    expect(all).toContain("张三 ****3456");
  });
});
