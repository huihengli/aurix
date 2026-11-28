// 聊天页（运行时源 http://localhost:8100）：左会话栏、中对话（顶栏在对话上方）、右详情面板。
// 历史对话从运行时取（刷新页面后这段对话还在），列在左侧会话栏里。
// 授权接入与确认框是页面内的弹窗，但内容由执行器在 iframe 里画（见 components/ConfirmModal）。
import { AnimatePresence } from "motion/react";
import { useEffect, useState } from "react";
import { AuditReplay } from "./components/AuditReplay";
import { CashCalendar } from "./components/CashCalendar";
import { ConfirmModal } from "./components/ConfirmModal";
import { Conversation } from "./components/Conversation";
import { DetailPanel } from "./components/DetailPanel";
import { Sidebar } from "./components/Sidebar";
import { TopBar } from "./components/TopBar";
import { readConfirmMessage } from "./iframeMessages";
import { useChat } from "./store";

// 5 秒一次：运行时每 3 秒探活一次确认执行器，顶栏据此把"已授权"换成"执行器未运行"，
// 间隔太长会让用户以为链路还是通的（本机接口，成本可以忽略）
const STATUS_EVERY_MS = 5_000;
const OUTBOX_EVERY_MS = 4_000;

export function App() {
  const [calendarOpen, setCalendarOpen] = useState(false);
  const refreshStatus = useChat((s) => s.refreshStatus);
  const pollOutbox = useChat((s) => s.pollOutbox);
  const restore = useChat((s) => s.restore);
  const authorized = useChat((s) => s.status?.authorized ?? false);
  const confirmModal = useChat((s) => s.confirmModal);
  const closeConfirmModal = useChat((s) => s.closeConfirmModal);
  const setConfirmCount = useChat((s) => s.setConfirmCount);
  const setConfirmFrame = useChat((s) => s.setConfirmFrame);
  const setConfirmHeight = useChat((s) => s.setConfirmHeight);
  const setConfirmIdle = useChat((s) => s.setConfirmIdle);
  const setAuthorizeFinished = useChat((s) => s.setAuthorizeFinished);

  useEffect(() => {
    void refreshStatus();
    const a = setInterval(() => void refreshStatus(), STATUS_EVERY_MS);
    const b = setInterval(() => void pollOutbox(), OUTBOX_EVERY_MS);
    // 切回页面时立刻刷新一次（银行时钟可能在别处被拨动）
    const onVis = () => document.visibilityState === "visible" && void refreshStatus();
    document.addEventListener("visibilitychange", onVis);
    return () => {
      clearInterval(a);
      clearInterval(b);
      document.removeEventListener("visibilitychange", onVis);
    };
  }, [refreshStatus, pollOutbox]);

  // 弹窗里的执行器只发几件固定的事：已加载、授权完成、只剩几个待确认、内容高度。来源必须是
  // 嵌的那个执行器源，别的页面的消息一律不认；消息里本来也没有金额、对方与 nonce
  useEffect(() => {
    const onMessage = (e: MessageEvent) => {
      const msg = readConfirmMessage(e.origin, e.data);
      if (!msg) return;
      if (msg.kind === "ready") setConfirmFrame("ready");
      else if (msg.kind === "authorized") {
        void refreshStatus();
        // 用户刚在这一下里提交了令牌：授权弹窗给几秒看结果，然后自己收起
        if (msg.fresh) setAuthorizeFinished();
      } else if (msg.kind === "idle") setConfirmIdle(true);
      else if (msg.kind === "height") setConfirmHeight(msg.px);
      else setConfirmCount(msg.count);
    };
    window.addEventListener("message", onMessage);
    return () => window.removeEventListener("message", onMessage);
  }, [refreshStatus, setConfirmCount, setConfirmFrame, setConfirmHeight, setConfirmIdle, setAuthorizeFinished]);

  // 完成授权接入后把这一段对话补回来（没有授权时读不到历史，先显示空白输入页）。
  // restore 还会问一次"这一轮是不是还在跑"：刷新/切走时那一轮还没回来，就接着等它办完
  useEffect(() => {
    if (authorized) void restore();
  }, [authorized, restore]);

  return (
    <div className="flex h-full min-w-[1100px]">
      <Sidebar calendarOpen={calendarOpen} onCalendar={() => setCalendarOpen(true)}
        onChat={() => setCalendarOpen(false)} />
      <div className="flex min-h-0 min-w-0 flex-1 flex-col">
        <TopBar />
        <div className={calendarOpen ? "hidden" : "contents"}><Conversation /></div>
        {calendarOpen && <CashCalendar onBack={() => setCalendarOpen(false)} />}
      </div>
      {!calendarOpen && <DetailPanel />}
      <AuditReplay />
      <AnimatePresence>
        {confirmModal && (
          <ConfirmModal key={confirmModal} mode={confirmModal} onClose={closeConfirmModal} />
        )}
      </AnimatePresence>
    </div>
  );
}
