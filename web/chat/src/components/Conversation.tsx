// 中栏：消息流、阶段条、任务岛、输入框。首屏时输入框在空态中间（hero），有对话后落到底部。新内容出现时跟随滚动；用户手动上滚后停止跟随，再发送新消息时回到最新位置并恢复跟随。
import { useEffect, useRef, useState } from "react";
import { useChat } from "../store";
import { Composer, ComposerHint } from "./Composer";
import { EmptyState } from "./EmptyState";
import { MessageView } from "./MessageView";
import { StageBar } from "./StageBar";
import { TaskIsland } from "./TaskIsland";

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

  // 上滚看历史后（follow=false）再发送新消息：回到最新位置并恢复跟随——发送是用户主动的动作，
  // 说明他不再看历史了。只收到新内容（回复/提醒）则不打断阅读位置，维持停止跟随
  useEffect(() => {
    if (userCount > seenUserCount.current) setFollow(true);
    seenUserCount.current = userCount;
  }, [userCount]);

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
      // 回到首屏（新对话）：从顶部开始，并恢复跟随，发出第一句后照常滚到底
      setFollow(true);
      scroller.current?.scrollTo({ top: 0 });
      return;
    }
    if (follow) scroller.current?.scrollTo({ top: scroller.current.scrollHeight, behavior: "smooth" });
  }, [messages.length, pending, follow, empty]);

  return (
    <main className="flex min-h-0 min-w-0 flex-1 flex-col">
      <div
        ref={scroller}
        onScroll={(e) => {
          if (empty) return;
          const el = e.currentTarget;
          setFollow(el.scrollHeight - el.scrollTop - el.clientHeight < 48);
        }}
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
