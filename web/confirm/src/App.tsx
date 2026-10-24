// 确认应用（执行器源 http://127.0.0.1:8200/ui/app/）：未授权时显示授权接入页，
// 已授权时轮询待处理的确认框。窗口顶部固定提示与聊天页有意区分。
import { useCallback, useEffect, useRef, useState } from "react";
import { bankClock } from "@shared/format";
import { api, ApiError, type Dialog, type UiSession } from "./api";
import { Authorize } from "./Authorize";
import { DialogView } from "./DialogView";

const POLL_MS = 1000;
const CLOSED_LINGER_MS = 5000;
const FIXED_NOTICE = "此操作由助手发起，只有你本人可以确认或拒绝";

function Frame({
  children,
  session,
  notice = true,
}: {
  children: React.ReactNode;
  session: UiSession | null;
  notice?: boolean;
}) {
  return (
    <div className="flex min-h-full min-w-[1100px] flex-col bg-frame">
      <header className="flex h-14 items-center gap-3 px-8 text-white">
        <div className="grid size-8 place-items-center rounded-lg bg-amber text-[13px] font-bold text-frame">✓</div>
        <div>
          <div className="text-[15px] font-semibold leading-tight">Aurix 确认窗口</div>
          <div className="text-[11px] leading-tight text-white/60">确认执行器 · 独立于聊天页</div>
        </div>
        <div className="ml-auto text-[12px] text-white/70">
          {session?.authorized ? (
            <>
              已授权 <span className="font-mono">{session.grant_id}</span> · 至 {bankClock(session.expires_at)}
            </>
          ) : (
            "未授权"
          )}
        </div>
      </header>
      {notice && <div className="bg-amber px-8 py-2 text-center text-[13px] font-medium text-frame">{FIXED_NOTICE}</div>}
      <main className="flex flex-1 justify-center bg-[#efece4] px-8 py-10">
        <div className="w-full max-w-[640px]">{children}</div>
      </main>
    </div>
  );
}

export function App() {
  const [session, setSession] = useState<UiSession | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [wantAuthorize, setWantAuthorize] = useState(() => location.hash === "#/authorize");

  const refresh = useCallback(() => {
    api.session().then(
      (s) => {
        setSession(s);
        setError(null);
      },
      (e: unknown) => setError(e instanceof ApiError ? e.message : "连不上确认执行器"),
    );
  }, []);
  useEffect(() => {
    refresh();
    // 在别的标签页完成授权（或授权过期）后，切回来时重新探测一次
    const onVis = () => document.visibilityState === "visible" && refresh();
    document.addEventListener("visibilitychange", onVis);
    return () => document.removeEventListener("visibilitychange", onVis);
  }, [refresh]);

  if (!session)
    return (
      <Frame session={null}>
        <div className="text-center text-[14px] text-ink-2">{error ?? "正在连接确认执行器…"}</div>
      </Frame>
    );

  if (!session.authorized || wantAuthorize)
    return (
      <Frame session={session} notice={false}>
        <div className="rounded-2xl bg-paper p-8 shadow-pop">
          <h1 className="mb-5 text-[20px] font-semibold">授权接入</h1>
          <Authorize
            onDone={() => {
              setWantAuthorize(false);
              history.replaceState(null, "", location.pathname);
              refresh();
            }}
          />
        </div>
      </Frame>
    );

  return (
    <Frame session={session}>
      <Dialogs onUnauthorized={refresh} />
    </Frame>
  );
}

function Dialogs({ onUnauthorized }: { onUnauthorized: () => void }) {
  const [dialogs, setDialogs] = useState<Dialog[]>([]);
  const [closed, setClosed] = useState<Dialog[]>([]);
  const [error, setError] = useState<string | null>(null);
  const timers = useRef<ReturnType<typeof setTimeout>[]>([]);

  // 操作后的新模型整体替换旧的；关闭的框显示固定文案，几秒后收起
  const replace = useCallback((d: Dialog) => {
    if (d.state === "closed") {
      setDialogs((ds) => ds.filter((x) => x.confirmation_id !== d.confirmation_id));
      setClosed((cs) => [d, ...cs.filter((x) => x.confirmation_id !== d.confirmation_id)]);
      timers.current.push(
        setTimeout(() => setClosed((cs) => cs.filter((x) => x.confirmation_id !== d.confirmation_id)), CLOSED_LINGER_MS),
      );
    } else setDialogs((ds) => ds.map((x) => (x.confirmation_id === d.confirmation_id ? d : x)));
  }, []);

  useEffect(() => {
    let alive = true;
    const tick = () =>
      api.dialogs().then(
        (r) => {
          if (!alive) return;
          setError(null);
          setDialogs(r.dialogs.filter((d) => d.state !== "closed"));
        },
        (e: unknown) => {
          if (!alive) return;
          if (e instanceof ApiError && e.status === 401) onUnauthorized();
          else setError(e instanceof ApiError ? e.message : "读取确认框失败");
        },
      );
    void tick();
    const t = setInterval(tick, POLL_MS);
    return () => {
      alive = false;
      clearInterval(t);
      timers.current.forEach(clearTimeout);
    };
  }, [onUnauthorized]);

  const active = dialogs[0];
  return (
    <div className="space-y-4">
      {error && <div className="rounded-lg bg-red-soft px-4 py-2.5 text-[13px] text-red">{error}</div>}
      {closed.map((d) => (
        <DialogView key={`c-${d.confirmation_id}`} dialog={d} onChange={replace} />
      ))}
      {active ? (
        <>
          <DialogView key={active.confirmation_id} dialog={active} onChange={replace} />
          {dialogs.length > 1 && (
            <div className="text-center text-[12px] text-ink-3">还有 {dialogs.length - 1} 个确认在排队，处理完这一个后显示。</div>
          )}
        </>
      ) : (
        closed.length === 0 && (
          <div className="rounded-2xl border border-dashed border-ink-3/40 bg-paper/60 p-10 text-center">
            <div className="text-[16px] font-medium">没有待你确认的操作</div>
            <div className="mt-2 text-[13px] leading-relaxed text-ink-2">
              保持这个窗口打开。助手在聊天里提出需要确认的操作时，确认框会出现在这里。
            </div>
          </div>
        )
      )}
    </div>
  );
}
