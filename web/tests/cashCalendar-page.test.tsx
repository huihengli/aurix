import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { CashCalendar } from "../chat/src/components/CashCalendar";

afterEach(cleanup);

it("在独立资金日历上核对缺口、切换月份并移动试算日期", () => {
  const onBack = vi.fn();
  render(<CashCalendar onBack={onBack} />);
  fireEvent.click(screen.getByRole("button", { name: "查看示例" }));
  expect(screen.getByText("未来 7 天 · 3 笔待支付")).toBeTruthy();

  fireEvent.click(screen.getByRole("button", { name: "上个月" }));
  expect(screen.getByRole("heading", { name: "2026 年 11 月" })).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: /12 月 3 日预计差.*420/ }));
  expect(screen.getByRole("heading", { name: "2026 年 12 月" })).toBeTruthy();
  expect(within(screen.getByLabelText("支出明细")).getByText("信用卡还款")).toBeTruthy();

  const trial = within(screen.getByLabelText("消费试算"));
  fireEvent.change(trial.getByRole("textbox"), { target: { value: "今天买个 800 元的耳机" } });
  expect(trial.getByText(/试算后首次缺口.*1,220/)).toBeTruthy();
  expect(trial.getByText(/首个受影响的账单日.*信用卡还款/)).toBeTruthy();
  fireEvent.change(trial.getByLabelText("购买日期"), { target: { value: "2026-12-06" } });
  expect(trial.getByText(/试算后首次缺口.*420/)).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "返回对话" }));
  expect(onBack).toHaveBeenCalledOnce();
});
