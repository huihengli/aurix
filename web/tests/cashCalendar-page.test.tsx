import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { CashCalendar } from "../chat/src/components/CashCalendar";

afterEach(cleanup);

it("在独立资金日历上核对缺口、切换月份并核对本地预留", () => {
  const onBack = vi.fn();
  render(<CashCalendar onBack={onBack} />);
  fireEvent.click(screen.getByRole("button", { name: "查看示例" }));
  expect(screen.getByText("未来 7 天 · 3 笔待支付")).toBeTruthy();

  fireEvent.click(screen.getByRole("button", { name: "上个月" }));
  expect(screen.getByRole("heading", { name: "2026 年 11 月" })).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: /12 月 3 日预计差.*420/ }));
  expect(screen.getByRole("heading", { name: "2026 年 12 月" })).toBeTruthy();
  expect(within(screen.getByLabelText("资金去留")).getByText("信用卡还款")).toBeTruthy();

  const details = within(screen.getByLabelText("资金去留"));
  expect(details.getByText(/交通备用金 · 到期释放/)).toBeTruthy();
  const payment = screen.getByRole("button", { name: /12 月 3 日，预计支出/ });
  expect(within(payment).getByText("−¥1,260")).toBeTruthy();
  expect(within(payment).getByText("+¥200")).toBeTruthy();
  const rent = screen.getByRole("button", { name: /12 月 1 日，预计支出/ });
  expect(within(rent).getByText("−¥3,800")).toBeTruthy();
  expect(within(rent).queryByText("¥3,800")).toBeNull();
  fireEvent.click(rent);
  expect(details.getByText("房租")).toBeTruthy();
  expect(details.getByText("交通备用金")).toBeTruthy();
  expect(screen.queryByRole("textbox")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "返回对话" }));
  expect(onBack).toHaveBeenCalledOnce();
});
