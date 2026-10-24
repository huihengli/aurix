// 中栏：消息流、阶段条、输入框。新内容出现时跟随滚动；用户手动上滚后停止跟随。
import { motion } from "motion/react";
import { useEffect, useLayoutEffect, useRef, useState, type KeyboardEvent } from "react";
import { spring } from "@shared/motion";
import { useChat } from "../store";
import { MessageView } from "./MessageView";
import { StageBar } from "./StageBar";

function Empty() {
  return (
    <div className="mx-auto mt-[12vh] max-w-[520px] text-center">
      <div className="mx-auto grid size-14 place-items-center rounded-2xl bg-gradient-to-br from-brand to-[#6b4fe0] text-xl font-bold text-white shadow-pop">
        A
      </div>
      <h1 className="mt-5 text-[22px] font-semibold">今天想办点什么？</h1>
      <p className="mt-2 text-[14px] leading-relaxed text-ink-2">
        用一句话告诉我：转账、看账单、理财、管卡、管订阅，或者把几件事串起来。
        动钱的操作我只会提出方案，确认只能由你在独立的确认窗口里完成。
      </p>
      <div className="mt-6 grid grid-cols-3 gap-3 text-left text-[12px]">
        {[
          ["绿", "只读查询，自动执行", "bg-green-soft text-green"],
          ["黄", "需要你在确认窗口点确认", "bg-yellow-soft text-yellow"],
          ["红", "日累计超 1000 元等，需验证码", "bg-red-soft text-red"],
        ].map(([t, d, c]) => (
          <div key={t} className="rounded-xl border border-line bg-surface p-3">
            <span className={`inline-block rounded-chip px-2 py-0.5 text-[11px] font-medium ${c}`}>{t}</span>
            <div className="mt-1.5 text-ink-2">{d}</div>
          </div>
        ))}
      </div>
    </div>
  );
}

function Composer() {
  const { draft, setDraft, send, pending, locked } = useChat();
  const ref = useRef<HTMLTextAreaElement>(null);

  useLayoutEffect(() => {
    const el = ref.current;
    if (!el) return;
    el.style.height = "0px";
    el.style.height = `${Math.min(el.scrollHeight, 160)}px`;
  }, [draft]);

  useEffect(() => {
    if (draft) ref.current?.focus();
  }, [draft]);

  const disabled = locked;
  const onKey = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
      e.preventDefault();
      void send(draft);
    }
  };

  return (
    <div className="border-t border-line bg-surface/80 px-6 pt-3 pb-4 backdrop-blur">
      <div
        className={`mx-auto flex max-w-[860px] items-end gap-2 rounded-2xl border bg-surface px-3 py-2 shadow-card transition-colors ${
          disabled ? "border-line opacity-60" : "border-line-strong focus-within:border-brand/60"
        }`}
      >
        <textarea
          ref={ref}
          rows={1}
          value={draft}
          maxLength={2000}
          disabled={disabled}
          onChange={(e) => setDraft(e.target.value)}
          onKeyDown={onKey}
          placeholder={locked ? "会话已锁定，请按提示联系人工或重新授权" : "说说你想办的事，Enter 发送，Shift+Enter 换行"}
          className="max-h-40 flex-1 resize-none bg-transparent px-1 py-1.5 text-[14px] leading-relaxed outline-none placeholder:text-ink-3"
          autoComplete="off"
          spellCheck={false}
        />
        <motion.button
          type="button"
          whileTap={{ scale: 0.95 }}
          transition={spring.snappy}
          disabled={disabled || !!pending || !draft.trim()}
          onClick={() => void send(draft)}
          className="h-9 shrink-0 rounded-xl bg-brand px-4 text-[13px] font-medium text-white disabled:bg-line-strong"
        >
          {pending ? "处理中" : "发送"}
        </motion.button>
      </div>
      <div className="mx-auto mt-1.5 max-w-[860px] px-1 text-[11px] text-ink-3">
        不要在聊天里发送验证码、密码或令牌。聊天里的"确认""好的"不会被当作授权。
      </div>
    </div>
  );
}

export function Conversation() {
  const messages = useChat((s) => s.messages);
  const pending = useChat((s) => s.pending);
  const scroller = useRef<HTMLDivElement>(null);
  const [follow, setFollow] = useState(true);

  // 淡入期间内容高度在变：用 ResizeObserver 持续跟随到底部
  useEffect(() => {
    const el = scroller.current;
    const inner = el?.firstElementChild;
    if (!el || !inner) return;
    const ro = new ResizeObserver(() => {
      if (follow) el.scrollTo({ top: el.scrollHeight });
    });
    ro.observe(inner);
    return () => ro.disconnect();
  }, [follow]);

  useEffect(() => {
    if (follow) scroller.current?.scrollTo({ top: scroller.current.scrollHeight, behavior: "smooth" });
  }, [messages.length, pending, follow]);

  return (
    <main className="flex min-w-0 flex-1 flex-col">
      <div
        ref={scroller}
        onScroll={(e) => {
          const el = e.currentTarget;
          setFollow(el.scrollHeight - el.scrollTop - el.clientHeight < 48);
        }}
        className="flex-1 overflow-y-auto"
      >
        <div className="mx-auto max-w-[860px] space-y-5 px-6 py-6">
          {messages.length === 0 && !pending ? <Empty /> : messages.map((m) => <MessageView key={m.id} m={m} />)}
          <StageBar />
        </div>
      </div>
      <Composer />
    </main>
  );
}
