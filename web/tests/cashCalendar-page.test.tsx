import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { Status } from "../chat/src/api";
import { CashCalendar } from "../chat/src/components/CashCalendar";
import { useChat } from "../chat/src/store";

const statusOf = (over: Partial<Status> = {}): Status => ({
  bank_time: "2026-12-01T09:00:00+08:00",
  authorized: true,
  grant_id: "grt_x",
  expires_at: null,
  auth_state: "ok",
  auth_error: null,
  auth_checked_at: null,
  executor_online: true,
  executor_linked: true,
  vault_key_ephemeral: false,
  ...over,
});

afterEach(() => {
  cleanup();
  useChat.setState({ status: null });
  vi.unstubAllGlobals();
});

it("在独立预算日历上核对缺口、切换月份并核对本地预留", () => {
  const onBack = vi.fn();
  render(<CashCalendar onBack={onBack} />);
  fireEvent.click(screen.getByRole("button", { name: "查看示例" }));
  expect(screen.getByText("未来 7 天 · 3 笔待支付")).toBeTruthy();

  fireEvent.click(screen.getByRole("button", { name: "上个月" }));
  expect(screen.getByRole("heading", { name: "2026 年 11 月" })).toBeTruthy();
  // 示例数据里有每期 30 元的自动存钱：到 12-03 已占 5 期（11-29～12-03）共 150 元，
  // 所以那天可支配缺口是 420 + 150 = 570 元
  fireEvent.click(screen.getByRole("button", { name: /12 月 3 日预计差 ¥570/ }));
  expect(screen.getByRole("heading", { name: "2026 年 12 月" })).toBeTruthy();
  expect(within(screen.getByLabelText("资金去留")).getByText("信用卡还款")).toBeTruthy();

  const details = within(screen.getByLabelText("资金去留"));
  // 详情里的金额按方向着色：支出红、到期释放（收入）绿
  expect(details.getByText("信用卡还款")).toBeTruthy();
  expect(details.getByText("−¥1,260").className).toContain("text-red");
  expect(details.getByText("+¥200").className).toContain("text-green");
  expect(details.getByText("Aurix 本地预留 · 已到期释放")).toBeTruthy();
  // 格子里只显示当天净额：12-03 信用卡还款 1,260 与预留释放 200 相抵
  const payment = screen.getByRole("button", { name: /12 月 3 日，当天净流出/ });
  expect(within(payment).getByText("−¥1,060")).toBeTruthy();
  expect(within(payment).queryByText("−¥1,260")).toBeNull();
  expect(within(payment).queryByText("+¥200")).toBeNull();
  // 另一个数字是自动存钱的「存」标记（示例数据里有每天 30 元的计划），不是账单金额重复
  expect(within(payment).getAllByText(/¥/).map((node) => node.textContent)).toEqual([
    "−¥1,060",
    "存 ¥30",
  ]);
  const rent = screen.getByRole("button", { name: /12 月 1 日，当天净流出/ });
  expect(within(rent).getByText("−¥3,800")).toBeTruthy();
  expect(within(rent).queryByText("¥3,800")).toBeNull();
  fireEvent.click(rent);
  expect(details.getByText("房租")).toBeTruthy();
  expect(details.getByText("交通备用金")).toBeTruthy();
  expect(screen.queryByRole("textbox")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "返回对话" }));
  expect(onBack).toHaveBeenCalledOnce();
});

it("日期格只显示当天净额并按方向整格变色，且日历上不再列银行代扣按钮", async () => {
  const live = {
    today: "2026-12-01",
    accounts: [{ id: "acc_1", name: "主账户", available: "5000" }],
    bills: [
      { id: "rent", account: "acc_1", date: "2026-12-02", amount: "3800", name: "房租", source: "澜台代扣" },
      { id: "card", account: "acc_1", date: "2026-12-03", amount: "100", name: "信用卡还款", source: "澜台定时转账" },
      { id: "cloud", account: "acc_1", date: "2026-12-04", amount: "9.9", name: "澜云盘", source: "澜台代扣" },
      // 定时转账提醒：只提醒、不自动转出，也不是预留
      { id: "plan1", account: "acc_1", date: "2026-12-06", amount: "50", name: "转给李四", source: "Aurix 定时转账提醒", remindOnly: true },
    ],
    mandateSummary: { received: 3, unusable: 1 },
    reservations: [
      { id: "trip", account: "acc_1", name: "交通备用金", amount: "200", until: "2026-12-03" },
      { id: "buffer", account: "acc_1", name: "备用金", amount: "300", until: "2026-12-05" },
    ],
  };
  vi.stubGlobal("fetch", vi.fn(async () => ({ ok: true, json: async () => live })));
  useChat.setState({ status: statusOf() });
  render(<CashCalendar onBack={() => {}} />);
  await screen.findByLabelText("30 天预算日历");

  // 银行代扣那一块按钮已移除：日历上只剩账单本身（右侧详情里的来源照常显示）
  expect(screen.queryByLabelText("银行代扣索引")).toBeNull();
  expect(screen.queryByText(/^银行代扣/)).toBeNull();
  expect(screen.queryByRole("button", { name: /房租 ¥3,800/ })).toBeNull();

  // 格子只放当天净额（支出与预留释放相抵），整格按净额方向变色：净流出红、净流入绿
  const rentCell = screen.getByRole("button", { name: /12 月 2 日，当天净流出 ¥3,800/ });
  expect(rentCell.className).toContain("bg-red-soft");
  expect(within(rentCell).getByText("−¥3,800")).toBeTruthy();
  // 12-03：信用卡还款 100 与预留释放 200 相抵，净流入 100
  const cardCell = screen.getByRole("button", { name: /12 月 3 日，当天净流入 ¥100/ });
  expect(cardCell.className).toContain("bg-green-soft");
  expect(within(cardCell).getAllByText(/¥/)).toHaveLength(1);
  expect(within(cardCell).getByText("+¥100")).toBeTruthy();
  const cloudCell = screen.getByRole("button", { name: /12 月 4 日，当天净流出 ¥9.90/ });
  expect(cloudCell.className).toContain("bg-red-soft");
  const bufferCell = screen.getByRole("button", { name: /12 月 5 日，当天净流入 ¥300/ });
  expect(bufferCell.className).toContain("bg-green-soft");
  // 不再用渐变底色：每格只有一种底色
  for (const cell of within(screen.getByLabelText("2026-12 日历")).getAllByRole("button")) {
    expect(cell.className).not.toContain("from-red-soft");
    expect(cell.className).not.toContain("bg-linear-to");
  }

  // 到期释放日就是 until 那天：占用期的最后一天显示"预留"，当天显示"释放"，不会两天各出现一次
  fireEvent.click(cloudCell);
  const held = within(screen.getByLabelText("资金去留"));
  expect(held.getByText("备用金")).toBeTruthy();
  expect(held.getByText("Aurix 本地预留 · 12 月 5 日 到期释放")).toBeTruthy();
  expect(held.getByText("−¥9.90").className).toContain("text-red");
  expect(held.queryByText(/^\+/)).toBeNull();
  expect(held.queryByText("Aurix 本地预留 · 已到期释放")).toBeNull();

  fireEvent.click(bufferCell);
  const freed = within(screen.getByLabelText("资金去留"));
  expect(freed.getByText("+¥300").className).toContain("text-green");
  expect(freed.getByText("Aurix 本地预留 · 已到期释放")).toBeTruthy();
  // 同一笔预留当天只出现一次：12-05 只剩"释放"这一条，没有再列成"预留至 12 月 5 日"
  expect(freed.getAllByText("备用金")).toHaveLength(1);
  expect(freed.queryByText(/12 月 5 日 到期释放/)).toBeNull();

  // 定时转账提醒在详情里写明"只提醒、不会自动转出"，不会让人误以为钱已经预留/扣掉
  fireEvent.click(screen.getByRole("button", { name: /12 月 6 日，当天净流出 ¥50/ }));
  const reminder = within(screen.getByLabelText("资金去留"));
  expect(reminder.getByText("转给李四")).toBeTruthy();
  expect(reminder.getByText("Aurix 定时转账提醒 · 到点只提醒，确认后才转出")).toBeTruthy();
});

it("固定收入的日期格与转出同口径（净额带颜色），管理入口是弹窗", async () => {
  const live = {
    today: "2026-12-01",
    accounts: [{ id: "acc_1", name: "活期账户 ****1001", available: "5000" }],
    bills: [
      { id: "rent", account: "acc_1", date: "2026-12-10", amount: "3800", name: "房租", source: "澜台代扣" },
    ],
    reservations: [],
    incomes: [
      { id: "sch_a1", account: "acc_1", date: "2026-12-10", amount: "8000", name: "工资", source: "Aurix 固定收入" },
    ],
  };
  const send = vi.fn(async () => {});
  vi.stubGlobal("fetch", vi.fn(async () => ({ ok: true, json: async () => live })));
  useChat.setState({ status: statusOf(), send });
  const onBack = vi.fn();
  render(<CashCalendar onBack={onBack} />);
  await screen.findByLabelText("30 天预算日历");

  // 格子里只有一个数字：8,000 工资 − 3,800 房租 = 净流入 4,200，绿底绿字，
  // 与转出同一套渲染（不再另写一行"入 +¥8,000"）
  const cell = screen.getByRole("button", { name: /12 月 10 日，当天净流入 ¥4,200/ });
  expect(cell.className).toContain("bg-green-soft");
  expect(within(cell).getByText("+¥4,200").className).toContain("text-green");
  expect(within(cell).getAllByText(/¥/)).toHaveLength(1);
  expect(within(cell).queryByText(/入 \+/)).toBeNull();

  fireEvent.click(cell);
  const details = within(screen.getByLabelText("资金去留"));
  expect(details.getByText("当天预计入账")).toBeTruthy();
  expect(details.getAllByText("+¥8,000")).toHaveLength(2); // 余额行 + 下方"预计入账"明细
  expect(details.getByText("−¥3,800")).toBeTruthy();
  // 展示口径要写明含未到账的预计收入，且与可支配分开
  expect(details.getByText("含预计收入（未到账）")).toBeTruthy();
  expect(details.getByText("¥9,200")).toBeTruthy();
  expect(details.getByText("Aurix 固定收入 · 预计入账、未到账")).toBeTruthy();

  // 管理入口是弹窗：表单只是拼一句用户话术，写库仍要回对话走确认框
  fireEvent.click(screen.getByRole("button", { name: /固定收入 · 1 条/ }));
  const dialog = screen.getByRole("dialog", { name: "固定收入管理" });
  const panel = within(dialog);
  const stop = panel.getByRole("button", { name: "停用「工资」" });
  // 停用是"减"的动作：红色调，且有明显的 hover 反馈（hover 时整块转实心红）
  expect(stop.className).toContain("bg-red-soft");
  expect(stop.className).toContain("text-red");
  expect(stop.className).toContain("hover:bg-red");
  expect(panel.getByRole("button", { name: "添加" }).className).toContain("bg-ink");
  fireEvent.click(panel.getByRole("button", { name: "添加" }));
  expect((await panel.findByRole("alert")).textContent).toContain("先填收入名称");
  fireEvent.change(panel.getByLabelText("收入名称"), { target: { value: "工资" } });
  fireEvent.change(panel.getByLabelText("金额（元）"), { target: { value: "8000" } });
  fireEvent.change(panel.getByLabelText("每月几号"), { target: { value: "10" } });
  fireEvent.click(panel.getByRole("button", { name: "添加" }));
  expect(send).toHaveBeenCalledWith("每月 10 日有 8000 元的工资收入，记进预算日历（固定收入）");
  expect(onBack).toHaveBeenCalled();

  fireEvent.click(panel.getByRole("button", { name: "停用「工资」" }));
  expect(send).toHaveBeenCalledWith("取消「工资」这条固定收入（编号 sch_a1）");

  // Esc 关闭弹窗，不改任何数据
  fireEvent.keyDown(dialog, { key: "Escape" });
  await waitFor(() => expect(screen.queryByRole("dialog", { name: "固定收入管理" })).toBeNull());
  expect(send).toHaveBeenCalledTimes(2);
});

it("自动存钱：日期格标出存钱计划、右侧单列占用，管理入口是弹窗且只拼话术", async () => {
  const live = {
    today: "2026-12-01",
    accounts: [{ id: "acc_1", name: "活期账户 ****1001", available: "5000" }],
    bills: [],
    reservations: [],
    // 每 3 天一期：12-01 已占、12-04 与 12-07 待占，12-10 截止释放
    savingsPlans: [
      {
        id: "svp_1", account: "acc_1", purpose: "买手机", target: "600", saved: "200",
        perAmount: "200", cadenceDays: 3, installments: 3, nextDate: "2026-12-04",
        deadline: "2026-12-10", status: "active", progress: 0.3333,
      },
    ],
    savings: [
      { planId: "svp_1", account: "acc_1", date: "2026-12-01", amount: "200", status: "held" },
      { planId: "svp_1", account: "acc_1", date: "2026-12-04", amount: "200", status: "pending" },
      { planId: "svp_1", account: "acc_1", date: "2026-12-07", amount: "200", status: "pending" },
    ],
  };
  const send = vi.fn(async () => {});
  vi.stubGlobal("fetch", vi.fn(async () => ({ ok: true, json: async () => live })));
  useChat.setState({ status: statusOf(), send });
  const onBack = vi.fn();
  render(<CashCalendar onBack={onBack} />);
  await screen.findByLabelText("30 天预算日历");

  // 12-04：当天有一期开始占用 → 格子标出「存 ¥200」，不重复显示账单金额（当天没有净额）
  const saving = screen.getByRole("button", { name: /12 月 4 日，当天自动存钱 ¥200（买手机），只是占用不含花掉/ });
  expect(within(saving).getAllByText(/¥/).map((node) => node.textContent)).toEqual(["存 ¥200"]);

  // 12-02：在占用期里但当天不新存 → 只挂一个「存」小标记，读屏说清占用中
  const occupying = screen.getByRole("button", { name: /12 月 2 日，自动存钱占用中 ¥200/ });
  expect(within(occupying).getByText("存")).toBeTruthy();
  expect(within(occupying).queryByText(/¥/)).toBeNull();

  // 截止日之后：计划释放，格子上不再有标记
  expect(screen.getByRole("button", { name: "12 月 10 日" })).toBeTruthy();

  fireEvent.click(occupying);
  const details = within(screen.getByLabelText("资金去留"));
  // 占用单独一行，且写明"不是预留"（与资金预留分开报）
  expect(details.getByText("自动存钱占用（不是预留）")).toBeTruthy();
  expect(details.getByText("¥200")).toBeTruthy(); // 只有 12-01 那一期在占
  expect(details.getByText("自动存钱")).toBeTruthy();
  expect(details.getByText("200 / 600 元")).toBeTruthy();
  expect(details.getByText(/每 3 天 200 元 · 占用中（当天不再新存） · 12 月 10 日 截止释放/)).toBeTruthy();
  // 可支配 = 余额 − 存钱占用（没有预留、没有未确认扣款）
  expect(details.getByText("预计日末可支配")).toBeTruthy();
  expect(details.getByText("¥4,800")).toBeTruthy();

  // 管理入口：弹窗里列出计划、可以停用；新增只是拼一句用户话术，写库仍走确认框
  fireEvent.click(screen.getByRole("button", { name: /自动存钱 · 1 个/ }));
  const dialog = screen.getByRole("dialog", { name: "自动存钱管理" });
  const panel = within(dialog);
  const stop = panel.getByRole("button", { name: "停用「买手机」" });
  expect(stop.className).toContain("bg-red-soft");
  expect(panel.getByText(/每 3 天 200 元/)).toBeTruthy();
  expect(panel.getByText("攒钱中")).toBeTruthy();

  fireEvent.click(panel.getByRole("button", { name: "添加" }));
  expect((await panel.findByRole("alert")).textContent).toContain("先填这笔钱打算用来干什么");
  fireEvent.change(panel.getByLabelText("这笔钱的用途"), { target: { value: "买手机" } });
  fireEvent.change(panel.getByLabelText("目标金额（元）"), { target: { value: "600" } });
  fireEvent.change(panel.getByLabelText("要攒到哪天"), { target: { value: "2026-12-20" } });
  fireEvent.change(panel.getByLabelText("多久存一次"), { target: { value: "3" } });
  fireEvent.click(panel.getByRole("button", { name: "添加" }));
  // 话术里必须带用户原话的目标金额、截止日、用途与"每 3 天"：参数来源校验才过得去
  expect(send).toHaveBeenCalledWith(
    "到 2026-12-20 之前我要攒出 600 元买手机，每 3 天存一次，从活期账户出",
  );
  expect(onBack).toHaveBeenCalled();

  fireEvent.click(panel.getByRole("button", { name: "停用「买手机」" }));
  expect(send).toHaveBeenCalledWith("停用「买手机」这个自动存钱计划（编号 svp_1）");

  fireEvent.keyDown(dialog, { key: "Escape" });
  await waitFor(() => expect(screen.queryByRole("dialog", { name: "自动存钱管理" })).toBeNull());
  expect(send).toHaveBeenCalledTimes(2);
});

it("扣款账户下拉可以切换账户并重算当天净额", async () => {
  const live = {
    today: "2026-12-01",
    accounts: [
      { id: "acc_1", name: "活期账户 ****1001", available: "5000" },
      { id: "acc_2", name: "储蓄账户 ****1002", available: "800" },
    ],
    bills: [
      { id: "rent", account: "acc_1", date: "2026-12-02", amount: "3800", name: "房租", source: "澜台代扣" },
    ],
    reservations: [],
  };
  vi.stubGlobal("fetch", vi.fn(async () => ({ ok: true, json: async () => live })));
  useChat.setState({ status: statusOf() });
  render(<CashCalendar onBack={() => {}} />);
  await screen.findByLabelText("30 天预算日历");

  const trigger = screen.getByRole("button", { name: /扣款账户/ });
  expect(trigger.getAttribute("aria-expanded")).toBe("false");
  expect(screen.queryByRole("listbox")).toBeNull();
  expect(screen.getByRole("button", { name: /12 月 2 日，当天净流出 ¥3,800/ })).toBeTruthy();

  // 展开后是自绘的 listbox：每项带账户名与可用余额
  fireEvent.click(trigger);
  expect(trigger.getAttribute("aria-expanded")).toBe("true");
  const list = screen.getByRole("listbox", { name: "扣款账户" });
  expect(within(list).getAllByRole("option")).toHaveLength(2);
  const first = within(list).getByRole("option", { name: /活期账户 \*\*\*\*1001/ });
  expect(within(first).getByText(/可用 5,000\.00 元/)).toBeTruthy();
  expect(first.getAttribute("aria-selected")).toBe("true");

  fireEvent.click(within(list).getByRole("option", { name: /储蓄账户/ }));
  expect(screen.queryByRole("listbox")).toBeNull();
  // 换账户后重新预测：储蓄账户当天没有这笔房租
  expect(screen.queryByRole("button", { name: /12 月 2 日，当天净流出/ })).toBeNull();
  expect(screen.getByRole("button", { name: "12 月 2 日" })).toBeTruthy();

  // 键盘：↓ 打开（焦点落在当前账户）、↑ 移到上一个、Enter 选中
  fireEvent.keyDown(screen.getByRole("button", { name: /扣款账户/ }), { key: "ArrowDown" });
  const again = screen.getByRole("listbox", { name: "扣款账户" });
  fireEvent.keyDown(again, { key: "ArrowUp" });
  fireEvent.keyDown(again, { key: "Enter" });
  expect(screen.queryByRole("listbox")).toBeNull();
  expect(screen.getByRole("button", { name: /12 月 2 日，当天净流出 ¥3,800/ })).toBeTruthy();

  // Esc 只关闭，不改选择
  fireEvent.keyDown(screen.getByRole("button", { name: /扣款账户/ }), { key: "Enter" });
  fireEvent.keyDown(screen.getByRole("listbox", { name: "扣款账户" }), { key: "Escape" });
  expect(screen.queryByRole("listbox")).toBeNull();
  expect(screen.getByRole("button", { name: /12 月 2 日，当天净流出 ¥3,800/ })).toBeTruthy();
});
