// 聊天页里的确认弹窗（docs/前端设计.md §3.3、§3.5）：遮罩 + iframe 装执行器的确认应用。
//
// 这个弹窗只是个"壳"：内容、数据行、风险、验证码输入框、确认与拒绝按钮全由执行器
// （127.0.0.1:8200）自己画，聊天页的脚本读不到 iframe 里的 DOM，也没有 UI 会话，
// 所以既看不到 nonce，也发不出确认——"用户同意"仍然只发生在执行器那边。
//
// 为了看起来不像"网页里嵌了个网页"：iframe 透明底、无边距、自己把内容高度报上来
// （postMessage），弹窗按这个高度长到刚好；只有内容比屏幕还高时才由弹窗滚动。
import { useEffect, useRef, useState } from "react";
import { motion } from "motion/react";
import { Icon } from "@shared/Icon";
import { ease } from "@shared/motion";
import { EXECUTOR_URL } from "../api";
import { EXECUTOR_ORIGIN } from "../iframeMessages";
import { useChat, type ConfirmModalMode } from "../store";

// 两个弹窗宽度不同（授权是表单，确认要放下数据行与两个等宽按钮）；高度由内容决定
const SIZE: Record<ConfirmModalMode, { width: string; title: string; fallbackHeight: number }> = {
  authorize: { width: "w-[520px]", title: "授权接入", fallbackHeight: 430 },
  dialog: { width: "w-[600px]", title: "待你确认", fallbackHeight: 420 },
};

// 执行器在 iframe 里报"我起来了"之前等多久就认定没连上。跨源拿不到加载失败事件，
// 只能靠这条消息判断：没有消息就是浏览器根本没请求到执行器（拒绝连接、被扩展拦下等）
const READY_TIMEOUT_MS = 4000;
// 执行器报"一条都不剩了"之后留多久收起（给人一点反应时间）
const IDLE_CLOSE_MS = 700;
// 兜底：万一 idle 没到，处理完这么久也收起来，省得挡住聊天
const AUTO_CLOSE_MS = 9000;
// 等待确认的那一轮已经返回（执行器那边必然已经出结果）：留足阅读时间再收
const RESULT_READ_MS = 4500;
// 授权成功后的停留时间（看授权编号与审计公钥指纹），然后自动收起
const AUTH_CLOSE_MS = 4000;
// 授权弹窗开着时自己盯 /status 的间隔
const AUTH_POLL_MS = 2000;
const OVERLAY_PAD = 24;
const HEAD_H = 36;
const FOOT_H = 32;

/** iframe 内容区的可用高度：占满屏幕去掉遮罩内边距，再减去弹窗头部与底部。 */
function availableHeight(): number {
  return Math.max(260, window.innerHeight - OVERLAY_PAD - HEAD_H - FOOT_H);
}

/** 还没收到"已加载"：稍等一会儿才显示，连得快时不闪一下 */
function Connecting() {
  return (
    <motion.div
      role="status"
      initial={{ opacity: 0 }}
      animate={{ opacity: 1 }}
      transition={{ duration: 0.2, delay: 0.3 }}
      className="m-auto flex items-center gap-2 text-[13px] text-ink-3"
    >
      <Icon name="loader" size={16} className="animate-spin motion-reduce:animate-none" />
      正在连接确认执行器…
    </motion.div>
  );
}

function Unreachable({ onReload }: { onReload: () => void }) {
  return (
    <div role="alert" className="m-auto flex max-w-[380px] flex-col items-center text-center">
      <span className="grid size-11 place-items-center rounded-full bg-yellow-soft text-yellow">
        <Icon name="alert" size={22} strokeWidth={1.75} />
      </span>
      <div className="mt-3.5 text-[16px] font-semibold text-ink">连不上确认执行器</div>
      <div className="mt-1.5 text-[13px] leading-relaxed text-ink-2">
        这个窗口的内容由独立的确认执行器提供，它现在没有响应，多半是进程没有启动。启动后点「重新加载」。
      </div>
      <code className="mt-3 rounded-lg bg-sunken px-3 py-1.5 font-mono text-[12.5px] text-ink">python -m aurix_executor</code>
      <button
        type="button"
        onClick={onReload}
        className="mt-4 flex h-9 items-center gap-1.5 rounded-[10px] bg-ink px-4 text-[13px] font-medium text-white transition-colors hover:bg-ink/85"
      >
        <Icon name="refresh" size={14} strokeWidth={2} />
        重新加载
      </button>
      <div className="mt-4 text-[11.5px] leading-relaxed text-ink-3">
        执行器已经在运行？检查浏览器扩展或系统代理有没有拦 <span className="font-mono">{EXECUTOR_ORIGIN}</span>，以及当前页面{" "}
        <span className="font-mono">{location.origin}</span> 是否在执行器允许嵌入的名单里。
      </div>
    </div>
  );
}

export function ConfirmModal({ mode, onClose }: { mode: ConfirmModalMode; onClose: () => void }) {
  const box = useRef<HTMLDivElement>(null);
  const seen = useChat((s) => s.dialogSeen);
  const count = useChat((s) => s.confirmCount);
  const frameReady = useChat((s) => s.confirmFrame === "ready");
  const frameHeight = useChat((s) => s.confirmHeight);
  const confirmIdle = useChat((s) => s.confirmIdle);
  const confirmFinished = useChat((s) => s.confirmFinished);
  const authorizeFinished = useChat((s) => s.authorizeFinished);
  const setConfirmFrame = useChat((s) => s.setConfirmFrame);
  const setConfirmHeight = useChat((s) => s.setConfirmHeight);
  const setConfirmIdle = useChat((s) => s.setConfirmIdle);
  const done = mode === "dialog" && seen && count === 0;
  // 换 key 重挂 iframe 就是重新加载（比关掉弹窗再打开更省事）
  const [frameKey, setFrameKey] = useState(0);
  const [unreachable, setUnreachable] = useState(false);
  const [avail, setAvail] = useState(availableHeight);

  useEffect(() => {
    const onResize = () => setAvail(availableHeight());
    window.addEventListener("resize", onResize);
    return () => window.removeEventListener("resize", onResize);
  }, []);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    document.addEventListener("keydown", onKey);
    box.current?.focus();
    return () => document.removeEventListener("keydown", onKey);
  }, [onClose]);

  useEffect(() => {
    setUnreachable(false);
    setConfirmFrame("loading");
    setConfirmHeight(null);
    setConfirmIdle(false);
    const t = setTimeout(() => {
      if (useChat.getState().confirmFrame !== "ready") setUnreachable(true);
    }, READY_TIMEOUT_MS);
    return () => clearTimeout(t);
  }, [frameKey, setConfirmFrame, setConfirmHeight, setConfirmIdle]);

  useEffect(() => {
    if (frameReady) setUnreachable(false);
  }, [frameReady]);

  // 执行器说"一条都不剩了"（也就是它那一屏已经显示"没有待你确认的操作"）：收起弹窗。
  // 只认本轮真的见过确认框的情况，免得刚打开、还没轮询到就自己关掉
  useEffect(() => {
    if (mode !== "dialog" || !seen || !confirmIdle) return;
    const t = setTimeout(onClose, IDLE_CLOSE_MS);
    return () => clearTimeout(t);
  }, [mode, seen, confirmIdle, onClose]);

  // 授权弹窗开着时自己盯一下 /status（2 秒一次，本机接口）：一变成"已授权"就收起。
  // 这条完全不经过 iframe 的 postMessage，消息万一没到也能关
  useEffect(() => {
    if (mode !== "authorize") return;
    const t = setInterval(() => void useChat.getState().refreshStatus(), AUTH_POLL_MS);
    return () => clearInterval(t);
  }, [mode]);

  // 授权成功：留几秒看授权编号、有效期与审计公钥指纹，然后自动收起
  useEffect(() => {
    if (mode !== "authorize" || !authorizeFinished) return;
    const t = setTimeout(onClose, AUTH_CLOSE_MS);
    return () => clearTimeout(t);
  }, [mode, authorizeFinished, onClose]);

  // 兜底：万一 idle 没到，处理完这么久也收起来，省得挡住聊天
  useEffect(() => {
    if (!done) return;
    const t = setTimeout(onClose, AUTO_CLOSE_MS);
    return () => clearTimeout(t);
  }, [done, onClose]);

  // 另一条完全独立的信号：等待确认的那一轮 /chat 已经返回，说明确认已经处理完。
  // 这条不经过 iframe 的消息通道，消息万一没到也能自己收起
  useEffect(() => {
    if (mode !== "dialog" || !confirmFinished) return;
    const t = setTimeout(onClose, RESULT_READ_MS);
    return () => clearTimeout(t);
  }, [mode, confirmFinished, onClose]);

  const { width, title, fallbackHeight } = SIZE[mode];
  const reload = () => setFrameKey((k) => k + 1);
  // 内容比屏幕还高时把 iframe 限高，让它自己滚动（操作按钮在它内部 sticky 钉底，始终可见）
  const frameH = Math.min(frameHeight ?? fallbackHeight, avail);

  return (
    <motion.div
      className="fixed inset-0 z-50 flex items-center justify-center bg-ink/40 p-3 backdrop-blur-[2px]"
      initial={{ opacity: 0 }}
      animate={{ opacity: 1 }}
      exit={{ opacity: 0 }}
      transition={{ duration: 0.16, ease: ease.out }}
      onMouseDown={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <motion.div
        ref={box}
        tabIndex={-1}
        role="dialog"
        aria-modal="true"
        aria-label={`${title} · 确认执行器`}
        initial={{ opacity: 0, y: 12, scale: 0.985 }}
        animate={{ opacity: 1, y: 0, scale: 1 }}
        exit={{ opacity: 0, y: 10, scale: 0.985 }}
        transition={{ type: "spring", stiffness: 280, damping: 30, mass: 0.75 }}
        className={`flex max-h-[calc(100vh-32px)] ${width} flex-col overflow-hidden rounded-[18px] bg-paper shadow-[0_28px_80px_-20px_rgba(16,24,40,0.45)] ring-1 ring-black/10 outline-none`}
      >
        <header className="flex h-9 shrink-0 items-center gap-2 border-b border-line bg-surface px-3.5">
          <span className="grid size-4 shrink-0 place-items-center rounded-[5px] bg-amber text-white">
            <Icon name="shieldCheck" size={11} strokeWidth={2.25} />
          </span>
          <span className="shrink-0 text-[12.5px] font-medium text-ink">{title}</span>
          <span className="truncate font-mono text-[10px] text-ink-3">{EXECUTOR_ORIGIN}</span>
          <div className="ml-auto flex shrink-0 items-center gap-0.5">
            <button
              type="button"
              onClick={reload}
              aria-label="重新加载弹窗内容"
              title="连不上执行器时点这里重新加载"
              className="grid size-7 place-items-center rounded-md text-ink-3 transition-colors hover:bg-sunken hover:text-ink"
            >
              <Icon name="refresh" size={14} strokeWidth={1.75} />
            </button>
            <button
              type="button"
              onClick={onClose}
              aria-label="关闭弹窗"
              className="grid size-7 place-items-center rounded-md text-ink-3 transition-colors hover:bg-sunken hover:text-ink"
            >
              <Icon name="x" size={15} strokeWidth={1.75} />
            </button>
          </div>
        </header>

        {/* 内容比屏幕还高时由这里滚动（头部与底部按钮始终可见），而不是在 iframe 里再滚一次 */}
        <div className="relative min-h-0 flex-1 overflow-y-auto overflow-x-hidden">
          <iframe
            key={frameKey}
            src={`${EXECUTOR_URL}?embed=${mode}`}
            title={`${title} · 确认执行器`}
            scrolling="no"
            style={{ height: frameH }}
            // 报"已加载"之前藏起来：没连上时框里是浏览器自带的错误页，不能露出来；
            // 藏的时候用 visibility，看不见的确认页也就点不到、Tab 不进去
            className={`block w-full border-0 transition-[height] duration-[220ms] ease-out ${frameReady ? "" : "invisible"}`}
          />
          {!frameReady && (
            <div className="absolute inset-0 flex overflow-y-auto bg-paper px-8 py-6">
              {unreachable ? <Unreachable onReload={reload} /> : <Connecting />}
            </div>
          )}
        </div>

        <footer className="flex h-8 shrink-0 items-center gap-3 border-t border-line bg-surface px-3.5 text-[11px] text-ink-3">
          <span className="truncate">
            {done || confirmIdle || confirmFinished || authorizeFinished
              ? "已处理完，弹窗即将自动关闭。"
              : mode === "authorize"
                ? "令牌只在确认执行器里填写，不经过聊天。"
                : "关闭弹窗不会取消操作，可从「待你确认」再次打开。"}
          </span>
          <a
            href={EXECUTOR_URL}
            target="_blank"
            rel="noopener noreferrer"
            className="ml-auto shrink-0 text-brand-ink/80 underline-offset-2 hover:underline"
          >
            在新窗口打开
          </a>
        </footer>
      </motion.div>
    </motion.div>
  );
}
