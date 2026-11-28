import { useEffect, useRef, useState } from "react";
import { Icon } from "@shared/Icon";
import { money } from "@shared/format";

export type AccountOption = { id: string; name: string; available: string };

/** 扣款账户选择器。
 *
 * 原生 `<select>` 的展开列表由系统绘制，改不了样式（字体、行高、间距都随操作系统），
 * 所以这里自己画一个 listbox：外观与聊天页一致，键盘同样可用
 * （↑↓ 移动、Enter 选中、Esc 关闭、Tab 离开），点击外部关闭。
 */
export function AccountPicker({
  accounts,
  value,
  onChange,
}: {
  accounts: AccountOption[];
  value: string;
  onChange: (id: string) => void;
}) {
  const [open, setOpen] = useState(false);
  const [activeIndex, setActiveIndex] = useState(0);
  const root = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const options = useRef<(HTMLLIElement | null)[]>([]);
  const selected = accounts.find((item) => item.id === value) ?? accounts[0];

  useEffect(() => {
    if (!open) return;
    const onDown = (event: MouseEvent) => {
      if (root.current && !root.current.contains(event.target as Node)) setOpen(false);
    };
    document.addEventListener("mousedown", onDown);
    return () => document.removeEventListener("mousedown", onDown);
  }, [open]);

  useEffect(() => {
    if (open) options.current[activeIndex]?.focus();
  }, [open, activeIndex]);

  function openList() {
    setActiveIndex(Math.max(0, accounts.findIndex((item) => item.id === value)));
    setOpen(true);
  }

  function close(refocus = true) {
    setOpen(false);
    if (refocus) trigger.current?.focus();
  }

  function choose(id: string) {
    close();
    if (id !== value) onChange(id);
  }

  function onTriggerKeyDown(event: React.KeyboardEvent<HTMLButtonElement>) {
    if (open) return; // 展开后焦点已经在选项上，按键交给选项处理
    if (event.key === "ArrowDown" || event.key === "ArrowUp" || event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      openList();
    }
  }

  function onListKeyDown(event: React.KeyboardEvent<HTMLUListElement>) {
    const last = accounts.length - 1;
    if (event.key === "ArrowDown") {
      event.preventDefault();
      setActiveIndex((index) => Math.min(index + 1, last));
    } else if (event.key === "ArrowUp") {
      event.preventDefault();
      setActiveIndex((index) => Math.max(index - 1, 0));
    } else if (event.key === "Home") {
      event.preventDefault();
      setActiveIndex(0);
    } else if (event.key === "End") {
      event.preventDefault();
      setActiveIndex(last);
    } else if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      const target = accounts[activeIndex];
      if (target) choose(target.id);
    } else if (event.key === "Escape") {
      event.preventDefault();
      close();
    } else if (event.key === "Tab") {
      close(false); // 不拦默认行为：焦点继续按 Tab 走向下一个控件
    }
  }

  return (
    <div ref={root} className="relative flex items-center gap-1.5">
      <span className="whitespace-nowrap text-xs text-ink-3">扣款账户</span>
      <button type="button" ref={trigger} aria-haspopup="listbox" aria-expanded={open}
        aria-label={`扣款账户：${selected?.name ?? ""}`}
        onClick={() => (open ? close() : openList())}
        onKeyDown={onTriggerKeyDown}
        className="flex max-w-[12rem] cursor-pointer items-center gap-1 rounded-chip border border-line bg-surface py-1 pl-2.5 pr-2 text-xs font-medium text-ink transition-colors hover:border-line-strong aria-expanded:border-brand/45 aria-expanded:bg-brand-soft/40">
        <span className="truncate">{selected?.name}</span>
        <Icon name="chevronDown" size={13}
          className={`shrink-0 text-ink-3 transition-transform ${open ? "rotate-180" : ""}`} />
      </button>
      {open && (
        <ul role="listbox" aria-label="扣款账户" onKeyDown={onListKeyDown}
          className="absolute top-full right-0 z-30 mt-1 w-[17rem] rounded-card border border-line bg-surface p-1 shadow-pop">
          {accounts.map((item, index) => {
            const on = item.id === value;
            return (
              <li key={item.id} role="option" aria-selected={on} tabIndex={-1}
                ref={(node) => { options.current[index] = node; }}
                onMouseEnter={() => setActiveIndex(index)}
                onClick={() => choose(item.id)}
                className={`flex cursor-pointer items-center justify-between gap-3 rounded-lg px-2.5 py-1.5 transition-colors ${on
                  ? "bg-brand-soft text-brand-ink" : index === activeIndex ? "bg-hover text-ink" : "text-ink-2"}`}>
                <span className="min-w-0">
                  <span className="block truncate text-[13px] font-medium">{item.name}</span>
                  <span className="block text-[11px] tabular-nums opacity-70">可用 {money(item.available)} 元</span>
                </span>
                {on && <Icon name="check" size={14} strokeWidth={2} className="shrink-0" />}
              </li>
            );
          })}
        </ul>
      )}
    </div>
  );
}
