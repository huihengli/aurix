// 中栏：消息流、阶段条、任务岛、输入框。首屏时输入框在空态中间（hero），有对话后落到底部。
// 新内容出现时跟随滚动；用户手动上滚后停止跟随，浮出「回到最新」按钮；
// 再发送新消息或点按钮都回到最新位置并恢复跟随。
import { AnimatePresence, motion } from "motion/react";
import { useEffect, useRef, useState } from "react";
import { Icon } from "@shared/Icon";
import { enter } from "@shared/motion";
import { useChat } from "../store";
import { Composer, ComposerHint } from "./Composer";
import { EmptyState } from "./EmptyState";
import { MessageView } from "./MessageView";
import { StageBar } from "./StageBar";
import { TaskIsland } from "./TaskIsland";

/** 距底部 48px 以内算"在最新位置"：跟随判定与「回到最新」按钮共用这一阈值 */
function isAtLatest(el: HTMLDivElement): boolean {
  return el.scrollHeight - el.scrollTop - el.clientHeight < 48;
}

export function Conversation() {
  const messages = useChat((s) => s.messages);
  const pending = useChat((s) => s.pending);
  const scroller = useRef<HTMLDivElement>(null);
  const [follow, setFollow] = useState(true);
  const empty = messages.length === 0 && !pending;
  // 「发送了新消息」的信号：只有用户消息条数增加才算，回复、提醒、系统消息都不算；
  // 切对话/补历史会把条数清零再增长，恢复跟随本来就是那里的行为，不会误伤
  const userCount = messages.reduce((n, m) => (m.role === "user" ? n + 1 : n), 0);
  const seenUserCount = useRef(userCount);
  // 程序发起的平滑滚动进行中：这期间的 scroll 事件是我们滚出来的，不是用户在上滚，
  // 不据此停跟随（否则动画中途「回到最新」会闪现、ResizeObserver 停跟）。
  // 到站由 scroll 事件解除；用户一接管（滚轮/触摸/拖滚动条）立刻解除
  const ridingRef = useRef(false);

  // 上滚看历史后（follow=false）再发送新消息：回到最新位置并恢复跟随——发送是用户主动的动作，
  // 说明他不再看历史了。只收到新内容（回复/提醒）则不打断阅读位置，维持停止跟随
  useEffect(() => {
    if (userCount > seenUserCount.current) setFollow(true);
    seenUserCount.current = userCount;
  }, [userCount]);

  // 回到最新位置：平滑滚到底部。已在最新位置就不必滚、也不标记 riding——没有滚动事件来解除它
  const toLatest = () => {
    const el = scroller.current;
    if (!el) return;
    setFollow(true);
    if (isAtLatest(el)) return;
    ridingRef.current = true;
    el.scrollTo({ top: el.scrollHeight, behavior: "smooth" });
  };

  // 用户接管：滚轮、触摸、按住滚动条都算，立刻解除程序滚动，之后的 scroll 事件恢复正常的跟随判定
  const releaseRiding = () => {
    ridingRef.current = false;
  };

  // 淡入期间内容高度在变：用 ResizeObserver 持续跟随到底部
  useEffect(() => {
    const el = scroller.current;
    const inner = el?.firstElementChild;
    if (!el || !inner) return;
    // 首屏不跟随：展开示例会让内容变高，跟到底部就把问候和输入框往上顶了
    const ro = new ResizeObserver(() => {
      if (follow && !empty) el.scrollTo({ top: el.scrollHeight });
    });
    ro.observe(inner);
    return () => ro.disconnect();
  }, [follow, empty]);

  useEffect(() => {
    if (empty) {
      // 回到首屏（新对话）：从顶部开始，并恢复跟随，发出第一句后照常滚到底。
      // 顺带解除上一段对话可能还挂着的程序滚动标记
      ridingRef.current = false;
      setFollow(true);
      scroller.current?.scrollTo({ top: 0 });
      return;
    }
    if (follow) toLatest();
    // toLatest 只读 ref 与稳定状态；依赖照旧由消息数、轮次与跟随状态驱动
  }, [messages.length, pending, follow, empty]);

  return (
    <main className="flex min-h-0 min-w-0 flex-1 flex-col">
      <div className="relative flex min-h-0 min-w-0 flex-1 flex-col">
        <div
          ref={scroller}
          onScroll={(e) => {
            if (empty) return;
            const el = e.currentTarget;
            const atLatest = isAtLatest(el);
            // 程序滚动途中：位置是我们自己滚出来的，不更新跟随；到站才解除标记
            if (ridingRef.current) {
              if (!atLatest) return;
              ridingRef.current = false;
            }
            setFollow(atLatest);
          }}
          onWheel={releaseRiding}
          onTouchStart={releaseRiding}
          onPointerDown={releaseRiding}
          className="scrollbar-none min-h-0 flex-1 overflow-y-auto"
        >
          <div className="mx-auto max-w-[720px] space-y-6 px-6 py-6">
            {empty ? (
              <EmptyState />
            ) : (
              messages.map((m, i) => (
                // 只有最后一条的选项按钮还能点：这一轮一旦过去（有了新的用户消息或新的回复），
                // 旧气泡上的"选账户"按钮就只是历史记录，不能再把文字发进当前对话
                <MessageView key={m.id} m={m} current={i === messages.length - 1} />
              ))
            )}
            <StageBar />
          </div>
        </div>
        {/* 用户上滚后不再贴着最新位置：浮出「回到最新」，点击回到底部并恢复跟随。
            放在滚动容器的包装层里定位，输入框长高或任务岛出现时按钮都会跟着让位 */}
        <AnimatePresence>
          {!empty && !follow && (
            <motion.button
              key="jump-latest"
              type="button"
              initial={{ opacity: 0, y: 10 }}
              animate={{ opacity: 1, y: 0 }}
              exit={{ opacity: 0, y: 8 }}
              transition={enter.rise}
              whileTap={{ scale: 0.96 }}
              onClick={toLatest}
              title="滚动到最新对话位置"
              className="absolute bottom-3 left-0 right-0 z-10 mx-auto flex w-fit items-center gap-1.5 rounded-full border border-glass-line bg-glass px-3.5 py-1.5 text-[12.5px] font-medium text-ink shadow-card backdrop-blur-md"
            >
              <Icon name="chevronDown" size={14} strokeWidth={1.75} />
              回到最新
            </motion.button>
          )}
        </AnimatePresence>
      </div>
      <div className="mx-auto w-full max-w-[720px] shrink-0 px-6">
        <TaskIsland />
      </div>
      {!empty && (
        <div className="px-6 pt-3 pb-4">
          <div className="mx-auto max-w-[720px]">
            <Composer />
            <ComposerHint />
          </div>
        </div>
      )}
    </main>
  );
}
