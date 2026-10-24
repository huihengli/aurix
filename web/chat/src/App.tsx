// 聊天页（运行时源 http://localhost:8100）：左场景入口、中对话、右安全控制台，顶栏状态。
import { useEffect } from "react";
import { AuditReplay } from "./components/AuditReplay";
import { Conversation } from "./components/Conversation";
import { Scenarios } from "./components/Scenarios";
import { SecurityConsole } from "./components/SecurityConsole";
import { TopBar } from "./components/TopBar";
import { useChat } from "./store";

const STATUS_EVERY_MS = 10_000;
const OUTBOX_EVERY_MS = 4_000;

export function App() {
  const refreshStatus = useChat((s) => s.refreshStatus);
  const pollOutbox = useChat((s) => s.pollOutbox);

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

  return (
    <div className="flex h-full min-w-[1100px] flex-col">
      <TopBar />
      <div className="flex min-h-0 flex-1">
        <Scenarios />
        <Conversation />
        <SecurityConsole />
      </div>
      <AuditReplay />
    </div>
  );
}
