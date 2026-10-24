// 聊天页（运行时源 http://localhost:8100）：左场景入口、中对话、右安全控制台，顶栏状态。
// 历史对话从运行时取（刷新页面后这段对话还在），抽屉叠在上面，不占三栏的宽度。
import { useEffect } from "react";
import { AuditReplay } from "./components/AuditReplay";
import { Conversation } from "./components/Conversation";
import { HistoryPanel } from "./components/HistoryPanel";
import { Scenarios } from "./components/Scenarios";
import { SecurityConsole } from "./components/SecurityConsole";
import { TopBar } from "./components/TopBar";
import { useChat } from "./store";

const STATUS_EVERY_MS = 10_000;
const OUTBOX_EVERY_MS = 4_000;

export function App() {
  const refreshStatus = useChat((s) => s.refreshStatus);
  const pollOutbox = useChat((s) => s.pollOutbox);
  const hydrate = useChat((s) => s.hydrate);
  const authorized = useChat((s) => s.status?.authorized ?? false);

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

  // 完成授权接入后把这一段对话补回来（没有授权时读不到历史，先显示空白输入页）
  useEffect(() => {
    if (authorized) void hydrate();
  }, [authorized, hydrate]);

  return (
    <div className="flex h-full min-w-[1100px] flex-col">
      <TopBar />
      <div className="flex min-h-0 flex-1">
        <Scenarios />
        <Conversation />
        <SecurityConsole />
      </div>
      <AuditReplay />
      <HistoryPanel />
    </div>
  );
}
