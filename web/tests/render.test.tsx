// 渲染规则（docs/前端设计.md §5.1、§9.1）：回复、商户名一律按纯文本显示，脚本不执行。
import { render } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { cents, money } from "../shared/format";
import { PlainText } from "../shared/PlainText";
import { blocks, inlines, units, type Unit } from "../shared/text";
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

  it("加粗渲染为 strong，尾号标签与前面的文字依次淡入，不抢先出现", () => {
    const { container } = render(<PlainText text="给 **李四** 转 200.00 元，卡尾号1002 已冻结" animate />);
    expect(container.querySelector("strong")?.textContent).toBe("李四");
    const delays = [...container.querySelectorAll<HTMLElement>(".aurix-unit")].map((e) => ({
      text: e.textContent ?? "",
      delay: parseInt(e.style.animationDelay, 10),
    }));
    const chip = delays.find((d) => d.text.includes("1002"));
    const before = delays.find((d) => d.text.includes("200.00 元"));
    expect(chip && before && chip.delay > before.delay).toBe(true);
    // 每一块都在动画里，没有游离在外、先显示出来的元素
    expect(container.querySelectorAll("p > :not(.aurix-unit)").length).toBe(0);
  });

  it("列表序号与本行第一块一起淡入，不先于文字出现", () => {
    const { container } = render(<PlainText text={"本月支出：\n- 外卖 1,206.00 元\n- 会员 68 元"} animate />);
    const rows = [...container.querySelectorAll<HTMLElement>("div.flex.gap-2")];
    expect(rows.length).toBe(2);
    for (const row of rows) {
      const [mark, first] = row.querySelectorAll<HTMLElement>(".aurix-unit");
      expect(mark?.textContent).toBe("•");
      expect(mark?.style.animationDelay).toBe(first?.style.animationDelay);
    }
    // 第二行的序号晚于第一行的文字
    const d = (el: Element | undefined) => parseInt((el as HTMLElement | undefined)?.style.animationDelay ?? "", 10);
    expect(d(rows[1]?.querySelector(".aurix-unit") ?? undefined)).toBeGreaterThan(d(rows[0]?.querySelector(".aurix-unit") ?? undefined));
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

  it("数字序号后面没有空格也是列表项（1.活期账户）", () => {
    const bs = blocks("请选择账户：\n1.活期账户（尾号1001）\n2.储蓄账户（尾号1002）");
    expect(bs.map((b) => b.t)).toEqual(["p", "li", "li"]);
    expect(bs.slice(1).map((b) => (b.t === "li" ? b.mark : ""))).toEqual(["1.", "2."]);
    const first = bs[1];
    if (first?.t !== "li") throw new Error("不是列表项");
    expect(first.inl[0]).toEqual({ t: "text", v: "活期账户（" });
    expect(first.inl[1]).toEqual({ t: "tail", v: "1001" });
    // 同一个意思的其它写法：中文顿号、右括号、全角括号包住序号、带圈数字
    expect(blocks("1、活期账户\n2）储蓄账户").map((b) => (b.t === "li" ? b.mark : b.t))).toEqual(["1.", "2."]);
    expect(blocks("（1）活期账户\n①储蓄账户").map((b) => (b.t === "li" ? b.mark : b.t))).toEqual(["1.", "①"]);
  });

  it("小数、日期与负数金额不当作列表项", () => {
    for (const s of ["1.5 亿元的收益", "2026.05.01 的流水", "-1500.00 元的手续费"]) {
      expect(blocks(s).map((b) => b.t)).toEqual(["p"]);
    }
  });

  it("系统注记那一行不显示，其它内容一个字不动", () => {
    // 后端在回复出口已经去掉（compose/markers.py），这里兜住旧历史与任何漏网
    const bs = blocks("〔给用户的选项，用户可以回复编号〕\n1.活期账户（尾号1001）\n2.储蓄账户（尾号1002）");
    expect(bs.map((b) => b.t)).toEqual(["li", "li"]);
    const { container } = render(<PlainText text={"请选择账户：\n〔给用户的选项，用户可以回复编号〕\n1.活期账户"} />);
    expect(container.textContent).toBe("请选择账户：1.活期账户");
    // 句中出现的方括号占位符照常显示
    expect(blocks("请输入〔验证码已隐藏〕。").map((b) => b.t)).toEqual(["p"]);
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

  it("识别加粗、行内代码与小标题；掩码尾号不当作加粗", () => {
    expect(inlines("**注意**：`OTP`")).toEqual([
      { t: "strong", v: [{ t: "text", v: "注意" }] },
      { t: "text", v: "：" },
      { t: "code", v: "OTP" },
    ]);
    expect(inlines("卡 ****8821")).toEqual([{ t: "text", v: "卡 " }, { t: "tail", v: "8821" }]);
    expect(blocks("### 本月账单\n正文").map((b) => b.t)).toEqual(["h", "p"]);
  });

  it("加粗的年份不当成尾号", () => {
    // 审计 trc_ecb0c8ae42c81802：回复写"都会在 **2026-11-30** 触发"，加粗的开标记 ** 加四位数字
    // 命中了掩码尾号，页面上凭空出现「尾号 2026」，收尾的 ** 还漏进正文。
    expect(inlines("都会在 **2026-11-30** 触发")).toEqual([
      { t: "text", v: "都会在 " },
      { t: "strong", v: [{ t: "text", v: "2026-11-30" }] },
      { t: "text", v: " 触发" },
    ]);
    expect(inlines("**2026 年 10 月账单**")).toEqual([
      { t: "strong", v: [{ t: "text", v: "2026 年 10 月账单" }] },
    ]);
    // 模型把尾号本身加粗：整段是加粗，既不切成尾号胶囊，也不漏出 **
    expect(inlines("尾号**1002**已冻结")).toEqual([
      { t: "text", v: "尾号" },
      { t: "strong", v: [{ t: "text", v: "1002" }] },
      { t: "text", v: "已冻结" },
    ]);
    // 掩码（四个星号）照旧是尾号标签
    expect(inlines("活期账户（****1001）")).toEqual([
      { t: "text", v: "活期账户（" },
      { t: "tail", v: "1001" },
      { t: "text", v: "）" },
    ]);
    // 掩码写在加粗里（模型常用这种标题行）：整段是加粗，里面的掩码照常出标签、不漏 **
    // （审计 trc_ea47a92b7a2a1f4b：`**活期账户（****1001）**` 的加粗曾在掩码的前两个星号处提前收尾）
    expect(inlines("**活期账户（****1001）**：支出 22,365.74 元")).toEqual([
      {
        t: "strong",
        v: [
          { t: "text", v: "活期账户（" },
          { t: "tail", v: "1001" },
          { t: "text", v: "）" },
        ],
      },
      { t: "text", v: "：支出 22,365.74 元" },
    ]);
  });
});

const show = (u: Unit) => u.map((p) => (p.t === "text" ? p.v : `<${p.v}>`)).join("");
const unitsOf = (s: string) => {
  const b = blocks(s)[0];
  return b && "inl" in b ? units(b.inl).map(show) : [];
};

describe("表格", () => {
  const md = [
    "本月支出如下：",
    "| 类别 | 金额 | 备注 |",
    "| --- | --- | --- |",
    "| 外卖 | 1,206.00 元 | **最高** |",
    "| 会员 | 68.00 元 | 尾号1002 扣费 |",
    "| 含竖线 | 1 元 | a \\| b |",
    "之后的正文",
  ].join("\n");

  it("解析表头、行与对齐；表格前后的正文不受影响", () => {
    const bs = blocks(md);
    expect(bs.map((b) => b.t)).toEqual(["p", "table", "p"]);
    const t = bs[1];
    if (t?.t !== "table") throw new Error("not a table");
    expect(t.head.length).toBe(3);
    expect(t.rows.length).toBe(3);
    expect(t.align).toEqual(["left", "right", "left"]); // 金额列全是数字：右对齐
    expect(t.rows[2]?.[2]).toEqual([{ t: "text", v: "a | b" }]); // \| 是单元格里的竖线
    expect(t.rows[0]?.[2]).toEqual([{ t: "strong", v: [{ t: "text", v: "最高" }] }]);
  });

  it("分隔行里的冒号决定对齐；列数不一致时补空或并入最后一格，不丢内容", () => {
    const t = blocks("|a|b|\n|:-:|--:|\n|1|\n|x|y|z|")[0];
    if (t?.t !== "table") throw new Error("not a table");
    expect(t.align).toEqual(["center", "right"]);
    expect(t.rows[0]?.[1]).toEqual([]);
    expect(t.rows[1]?.[1]).toEqual([{ t: "text", v: "y | z" }]);
  });

  it("没有分隔行的竖线文字不当作表格", () => {
    expect(blocks("A | B\n下一行").map((b) => b.t)).toEqual(["p", "p"]);
  });

  it("渲染为 table，单元格仍是纯文本，按行依次淡入", () => {
    const { container } = render(<PlainText text={md + "\n<img src=x onerror=alert(1)>"} animate />);
    expect(container.querySelectorAll("table th").length).toBe(3);
    expect(container.querySelectorAll("table tbody tr").length).toBe(3);
    expect(container.querySelector("img")).toBeNull();
    expect(container.querySelector("td strong")?.textContent).toBe("最高");
    const rowDelay = (tr: Element | undefined) =>
      parseInt((tr?.querySelector(".aurix-unit") as HTMLElement | null)?.style.animationDelay ?? "", 10);
    const trs = [...container.querySelectorAll("table tr")];
    // 表头 < 第一行 < 第二行；同一行的单元格共用一个延迟
    expect(rowDelay(trs[0])).toBeLessThan(rowDelay(trs[1]));
    expect(rowDelay(trs[1])).toBeLessThan(rowDelay(trs[2]));
    const sameRow = [...(trs[1]?.querySelectorAll<HTMLElement>(".aurix-unit") ?? [])].map((e) => e.style.animationDelay);
    expect(new Set(sameRow).size).toBe(1);
  });
});

describe("语义分块", () => {
  it("拼回去与原文的文字相同", () => {
    const s = "活期账户可用余额 50,800.00 元，本月已支出 3,215.50 元。Netflix 会员 15 号扣费。";
    expect(unitsOf(s).join("")).toBe(s);
  });

  it("金额连同单位是一块，中文按词合并成块", () => {
    const us = unitsOf("活期账户可用余额 50,800.00 元，需要验证码。");
    expect(us[0]).toBe("活期账户");
    expect(us.some((u) => u.includes("50,800.00 元"))).toBe(true);
    expect(us).toContain("需要验证码。");
  });

  it("短引导词并入后面的语义块；尾号标签按原文顺序出现", () => {
    const us = unitsOf("给 **李四** 转 1500.00 元（尾号4321）");
    expect(us[0]).toBe("给 李四 ");
    expect(us).toContain("转 1500.00 元");
    expect(us.indexOf("（<4321>）")).toBeGreaterThan(us.indexOf("转 1500.00 元"));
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

describe("/chat 响应结构（ReplyKind）", () => {
  const base = {
    session_id: "web_1",
    trace_id: "trc_1",
    reply: "我是 Aurix，只负责你在澜台银行的个人金融业务。",
    options: [],
    notices: [],
    plan_view: null,
    anchor: null,
  };

  it("接受角色边界的 off_scope / identity", async () => {
    const { ChatSchema } = await import("../chat/src/api");
    expect(ChatSchema.parse({ ...base, kind: "off_scope" }).kind).toBe("off_scope");
    expect(ChatSchema.parse({ ...base, kind: "identity" }).kind).toBe("identity");
  });

  it("未知 kind 不整包失败，降级为 reply", async () => {
    const { ChatSchema } = await import("../chat/src/api");
    const parsed = ChatSchema.parse({ ...base, kind: "brand_new_kind" });
    expect(parsed.kind).toBe("reply");
    expect(parsed.reply).toContain("Aurix");
  });
});
