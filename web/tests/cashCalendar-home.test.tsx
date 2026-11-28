import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { CashCalendar } from "../chat/src/components/CashCalendar";

afterEach(cleanup);

it("从首页发现缺口、核对原因并移动试算日期", () => {
  render(<CashCalendar />);
  fireEvent.click(screen.getByRole("button", { name: "查看示例" }));
  expect(screen.getByText("未来 7 天 · 3 笔待支付")).toBeTruthy();
  expect(screen.getByText(/12 月 3 日预计差.*420/)).toBeTruthy();

  const dialog = screen.getByLabelText("30 天资金日历") as HTMLDialogElement;
  dialog.showModal = vi.fn(() => { dialog.open = true; });
  dialog.close = vi.fn(() => { dialog.open = false; });
  fireEvent.click(screen.getByRole("button", { name: "查看缺口原因" }));
  expect(dialog.open).toBe(true);
  expect(within(screen.getByLabelText("支出明细")).getByText(/信用卡还款.*1,260/)).toBeTruthy();

  fireEvent.click(screen.getByRole("button", { name: "关闭" }));
  fireEvent.click(screen.getByRole("button", { name: "试算一笔消费" }));
  fireEvent.change(screen.getByLabelText("试算一笔消费"), { target: { value: "今天买个 800 元的耳机" } });
  expect(screen.getByText(/试算后首次缺口.*1,220.*信用卡还款/)).toBeTruthy();
  fireEvent.change(screen.getByLabelText("购买日期"), { target: { value: "2026-12-06" } });
  expect(screen.getByText(/试算后首次缺口.*420/)).toBeTruthy();
});
