// 输入框（docs/前端UIUX优化方案v2.md §4.6）：大圆角，内含「场景」菜单与圆形发送键。
// 首屏时居中作为主角（hero），有对话后落到底部（dock）。场景菜单只把话术填进输入框，不发送。
import { motion } from "motion/react";
import { useEffect, useLayoutEffect, useRef, useState, type KeyboardEvent } from "react";
import { Icon } from "@shared/Icon";
import { spring } from "@shared/motion";
import { TierChip } from "@shared/Tier";
import { SCENARIOS } from "../scenarios";
import { useChat } from "../store";

/** 首屏输入框在页面中部，菜单向下展开；底部输入框向上展开。 */
function ScenarioMenu({
  onPick,
  onClose,
  down,
}: {
  onPick: (text: string) => void;
  onClose: () => void;
  down: boolean;
}) {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const onDown = (e: MouseEvent) => {
      if (ref.current && !ref.current.contains(e.target as Node)) onClose();
    };
    const onKey = (e: globalThis.KeyboardEvent) => e.key === "Escape" && onClose();
    document.addEventListener("mousedown", onDown);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("mousedown", onDown);
      document.removeEventListener("keydown", onKey);
    };
  }, [onClose]);

  return (
    <div
      ref={ref}
      role="menu"
      className={`absolute left-0 z-20 ${down ? "top-full mt-2" : "bottom-full mb-2"} max-h-[60vh] w-[360px] overflow-y-auto rounded-card border border-line bg-surface p-2 shadow-pop`}
    >
      {SCENARIOS.map((sc) => (
        <div key={sc.id} className="px-2 py-1.5">
          <div className="flex items-center gap-2 py-1 text-[12px] font-semibold text-ink-2">
            <Icon name={sc.icon} size={15} />
            <span className="flex-1">{sc.title}</span>
            <TierChip tier={sc.maxTier} short />
          </div>
          {sc.examples.map((ex) => (
            <button
              key={ex}
              type="button"
              role="menuitem"
              onClick={() => onPick(ex)}
              className="block w-full rounded-lg px-2 py-1.5 text-left text-[13px] text-ink-2 hover:bg-hover hover:text-ink"
            >
              {ex}
            </button>
          ))}
        </div>
      ))}
    </div>
  );
}

export function Composer({ variant = "dock" }: { variant?: "hero" | "dock" }) {
  const { draft, setDraft, send, pending, locked } = useChat();
  const ref = useRef<HTMLTextAreaElement>(null);
  const [menu, setMenu] = useState(false);
  const hero = variant === "hero";
  const maxH = hero ? 200 : 160;

  useLayoutEffect(() => {
    const el = ref.current;
    if (!el) return;
    el.style.height = "0px";
    el.style.height = `${Math.min(el.scrollHeight, maxH)}px`;
  }, [draft, maxH]);

  useEffect(() => {
    if (draft) ref.current?.focus();
  }, [draft]);

  const disabled = locked;
  const canSend = !disabled && !pending && !!draft.trim();
  const onKey = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
      e.preventDefault();
      void send(draft);
    }
  };

  return (
    <div
      className={`relative flex flex-col gap-2 rounded-[20px] border bg-surface shadow-card transition-colors ${
        hero ? "px-4 pt-4 pb-3" : "px-4 pt-3 pb-2.5"
      } ${disabled ? "border-line opacity-60" : "border-line-strong focus-within:border-brand/50"}`}
    >
      <textarea
        ref={ref}
        rows={hero ? 2 : 1}
        value={draft}
        maxLength={2000}
        disabled={disabled}
        onChange={(e) => setDraft(e.target.value)}
        onKeyDown={onKey}
        aria-label="想办的事"
        placeholder={
          locked
            ? "会话已锁定，请按提示联系人工或重新授权"
            : hero
              ? "说说你想办的事，比如「给张三转 200 块，备注午饭」"
              : "说说你想办的事，Enter 发送，Shift+Enter 换行"
        }
        className="resize-none bg-transparent px-0.5 py-0.5 text-[15px] leading-relaxed outline-none placeholder:text-ink-3"
        style={{ maxHeight: maxH }}
        autoComplete="off"
        spellCheck={false}
      />
      <div className="flex items-center gap-2">
        <div className="relative">
          <button
            type="button"
            disabled={disabled}
            onClick={() => setMenu((v) => !v)}
            aria-haspopup="menu"
            aria-expanded={menu}
            className={`flex h-8 items-center gap-1.5 rounded-chip border px-3 text-[13px] transition-colors disabled:opacity-40 ${
              menu ? "border-brand/30 bg-brand-soft text-brand-ink" : "border-line bg-surface text-ink-2 hover:bg-hover"
            }`}
          >
            <Icon name="grid" size={15} />
            场景
          </button>
          {menu && (
            <ScenarioMenu
              down={hero}
              onClose={() => setMenu(false)}
              onPick={(t) => {
                setDraft(t);
                setMenu(false);
              }}
            />
          )}
        </div>
        <div className="flex-1" />
        <motion.button
          type="button"
          whileTap={{ scale: 0.95 }}
          transition={spring.snappy}
          disabled={!canSend}
          onClick={() => void send(draft)}
          aria-label={pending ? "处理中" : "发送"}
          title={pending ? "处理中" : "发送"}
          className="aurix-glow-host grid size-9 shrink-0 place-items-center rounded-full bg-brand text-white shadow-glow disabled:bg-line-strong disabled:shadow-none"
        >
          <Icon name={pending ? "loader" : "arrowUp"} size={18} strokeWidth={2} />
        </motion.button>
      </div>
    </div>
  );
}

/** 输入框下方的固定安全提示 */
export function ComposerHint() {
  return (
    <div className="mt-1.5 flex items-center gap-1.5 px-1 text-[12px] text-ink-3">
      <Icon name="shield" size={13} strokeWidth={1.75} className="shrink-0" />
      不要在聊天里发送验证码、密码或令牌。聊天里的"确认""好的"不会被当作授权。
    </div>
  );
}
