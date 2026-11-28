// 输入框（docs/前端UIUX优化方案v2.md §4.6）：大圆角、圆形发送键。首屏时作为主角（hero），有对话后落到底部（dock）。
// 预设提示词：首屏的入口是输入框下方的「更多」；底部输入框没有那一排，用「场景」按钮打开同一个弹框。只填不发。
import { AnimatePresence, motion, useReducedMotion } from "motion/react";
import { useEffect, useLayoutEffect, useRef, useState, type KeyboardEvent } from "react";
import { Icon } from "@shared/Icon";
import { spring } from "@shared/motion";
import { useChat } from "../store";
import { PromptLibrary } from "./PromptLibrary";

export function Composer({ variant = "dock" }: { variant?: "hero" | "dock" }) {
  const { draft, setDraft, send, pending, locked } = useChat();
  const ref = useRef<HTMLTextAreaElement>(null);
  const [library, setLibrary] = useState(false);
  const sceneRef = useRef<HTMLButtonElement>(null);
  const hero = variant === "hero";
  const maxH = hero ? 200 : 160;

  useLayoutEffect(() => {
    const el = ref.current;
    if (!el) return;
    el.style.height = "0px";
    el.style.height = `${Math.min(el.scrollHeight, maxH)}px`;
    // scrollHeight 是取整后的值（28.375 → 28），差的零点几像素会冒出滚动条；没到上限就不需要滚
    el.style.overflowY = el.scrollHeight > maxH ? "auto" : "hidden";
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
        {!hero && (
          <button
            ref={sceneRef}
            type="button"
            disabled={disabled}
            onClick={() => setLibrary(true)}
            aria-haspopup="dialog"
            aria-expanded={library}
            className="flex h-8 items-center gap-1.5 rounded-chip border border-line bg-surface px-3 text-[13px] text-ink-2 transition-colors hover:bg-hover disabled:opacity-40"
          >
            <Icon name="grid" size={15} />
            场景
          </button>
        )}
        <AnimatePresence>
          {library && (
            <PromptLibrary
              key="library"
              onClose={() => {
                setLibrary(false);
                sceneRef.current?.focus();
              }}
              onPick={(t) => {
                setLibrary(false);
                setDraft(t);
              }}
            />
          )}
        </AnimatePresence>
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
          {pending ? <PendingDots /> : <Icon name="arrowUp" size={18} strokeWidth={2} />}
        </motion.button>
      </div>
    </div>
  );
}

/** 发送中的三点指示（参考 Claude 的思考动效）：三点从左到右错拍弹起，随后向中心聚拢再散开，一轮 1.2 秒。
    替代原来的静态"太阳花"图标；只动 transform，prefers-reduced-motion 时降级为纯透明度脉冲 */
function PendingDots() {
  const reduce = useReducedMotion() ?? false;
  const dots: { y: number[]; x: number[] }[] = [
    // 一轮 1.2 秒的时间轴：三个点依次在 0.17 / 0.34 / 0.55 秒到达波峰，0.74 秒全部落定；
    // 0.74–0.96 秒外侧两点向中心聚拢（同时微微放大），最后 0.24 秒散开还原
    { y: [0, -3, 0, 0, 0, 0, 0], x: [0, 0, 0, 0, 0, 2.5, 0] },
    { y: [0, 0, -3, 0, 0, 0, 0], x: [0, 0, 0, 0, 0, 0, 0] },
    { y: [0, 0, 0, -3, 0, 0, 0], x: [0, 0, 0, 0, 0, -2.5, 0] },
  ];
  const scale = [1, 1, 1, 1, 1, 1.2, 1];
  const times = [0, 0.14, 0.28, 0.46, 0.62, 0.8, 1];
  if (reduce) {
    return (
      <span aria-hidden className="flex items-center gap-[3.5px]">
        {dots.map((_, i) => (
          <motion.span
            key={i}
            className="block size-[4px] rounded-full bg-current"
            animate={{ opacity: [1, 0.3, 1] }}
            transition={{ duration: 0.9, times: [0, 0.5, 1], repeat: Infinity, delay: i * 0.2, ease: "easeInOut" }}
          />
        ))}
      </span>
    );
  }
  return (
    <span aria-hidden className="flex items-center gap-[3.5px]">
      {dots.map((d, i) => (
        <motion.span
          key={i}
          className="block size-[4px] rounded-full bg-current"
          animate={{ y: d.y, x: d.x, scale }}
          transition={{ duration: 1.2, times, repeat: Infinity, ease: "easeInOut" }}
        />
      ))}
    </span>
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
