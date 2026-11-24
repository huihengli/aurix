// 确认应用（执行器源 http://127.0.0.1:8200/ui/app/）：未授权时显示授权接入页，
// 已授权时轮询待处理的确认框。
//
// 两种打开方式，内容一样、外壳不同：
// - 独立标签页：完整页（深色窗框 + 固定提示），与聊天页有意区分，作为回退入口；
// - 聊天页弹窗（`?embed=dialog` / `?embed=authorize`）：去掉页面外壳，尺寸由父页的弹窗决定。
import { useCallback, useEffect, useRef, useState } from "react";
import { bankClock } from "@shared/format";
import { Icon } from "@shared/Icon";
import { api, ApiError, type Dialog, type UiSession } from "./api";
import { Authorize } from "./Authorize";
import { DialogView } from "./DialogView";
import { toParent } from "./parent";
import { embedView } from "./session";

const POLL_MS = 1000;
// 结果卡片停留多久（父页会在这之后收到 idle 并收起弹窗）
const CLOSED_LINGER_MS = 4000;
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
        <div className="grid size-8 place-items-center rounded-lg bg-amber text-frame">
          <Icon name="shieldCheck" size={18} strokeWidth={2} />
        </div>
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
      {notice && (
        <div className="bg-amber px-8 py-2 text-center text-[13px] font-medium text-frame">{FIXED_NOTICE}</div>
      )}
      <main className="flex flex-1 justify-center bg-[#efece4] px-8 py-10">
        <div className="w-full max-w-[640px]">{children}</div>
      </main>
    </div>
  );
}

export function App() {
  const embed = embedView();
  const [session, setSession] = useState<UiSession | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [wantAuthorize, setWantAuthorize] = useState(
    () => embed === "authorize" || location.hash === "#/authorize",
  );
  const announced = useRef(false);

  // 嵌入模式下报一声"我起来了"：父页据此判断 iframe 是真的加载了执行器，
  // 还是浏览器根本没连上（那时不会有这条消息，父页会提示连不上执行器）
  useEffect(() => {
    toParent({ type: "ready" });
  }, []);

  // 嵌入模式：把自身内容高度报给父页，让弹窗长到刚好——里面就不会再有第二条滚动条
  useEffect(() => {
    if (!embed) return;
    document.documentElement.classList.add("aurix-embed");
    let last = 0;
    let raf = 0;
    const report = () => {
      raf = 0;
      const px = Math.ceil(document.body.getBoundingClientRect().height);
      if (px <= 0 || Math.abs(px - last) < 2) return;
      last = px;
      toParent({ type: "height", px });
    };
    const schedule = () => {
      if (!raf) raf = requestAnimationFrame(report);
    };
    const ro = new ResizeObserver(schedule);
    ro.observe(document.body);
    schedule();
    return () => {
      ro.disconnect();
      cancelAnimationFrame(raf);
      document.documentElement.classList.remove("aurix-embed");
    };
  }, [embed]);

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

  // 授权完成时告诉聊天页：它据此把顶栏的"未授权"换成已授权，并补回这段对话的历史。
  // 弹窗本身不关——审计公钥指纹还要给用户看，由用户自己关。
  useEffect(() => {
    if (!session?.authorized || announced.current) return;
    announced.current = true;
    toParent({ type: "authorized" });
  }, [session]);

  const finishAuthorize = () => {
    setWantAuthorize(false);
    if (!embed) history.replaceState(null, "", location.pathname);
    refresh();
  };

  const authorized = session?.authorized === true;
  const showAuthorize = session !== null && (!authorized || wantAuthorize);
  const content = !session ? (
    <div className="py-10 text-center text-[13px] text-ink-2">{error ?? "正在连接确认执行器…"}</div>
  ) : showAuthorize ? (
    <div className={embed ? "" : "rounded-2xl bg-paper p-6 shadow-pop"}>
      {/* 嵌入时标题由聊天页的弹窗头提供，卡片里不再重复一遍，也不再套一层边框 */}
      {!embed && <h1 className="mb-4 text-[18px] font-semibold">授权接入</h1>}
      <Authorize
        connect={session.connect}
        onDone={finishAuthorize}
        // 用户刚提交令牌成功：让聊天页把弹窗收起（打开时"本来就有授权"不算）
        onAuthorized={() => toParent({ type: "authorized", fresh: true })}
      />
    </div>
  ) : (
    <Dialogs onUnauthorized={refresh} />
  );

  if (embed)
    return (
      <div className="bg-paper">
        {/* 固定提示仍由执行器画（确认框只显示固定模板），但收成一条窄带 */}
        <div className="border-b border-amber/25 bg-amber-soft/70 px-4 py-1.5 text-center text-[11px] font-medium text-[#6b4a10]">
          {FIXED_NOTICE}
        </div>
        <div className="px-4 py-3">{content}</div>
      </div>
    );

  return <Frame session={session} notice={!showAuthorize}>{content}</Frame>;
}

function Dialogs({ onUnauthorized }: { onUnauthorized: () => void }) {
  const [dialogs, setDialogs] = useState<Dialog[]>([]);
  const [closed, setClosed] = useState<Dialog[]>([]);
  const [error, setError] = useState<string | null>(null);
  const timers = useRef<ReturnType<typeof setTimeout>[]>([]);
  const embed = embedView() !== null;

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

  // 嵌入模式：只告诉聊天页"还有几个在等"，据此决定弹窗什么时候可以收起
  useEffect(() => {
    toParent({ type: "dialogs", count: dialogs.length });
  }, [dialogs.length]);

  // 一条都不剩、结果卡片也已经收起（也就是这一屏显示"没有待你确认的操作"）：让聊天页收起弹窗。
  // 只在本轮真的显示过确认框之后才发，免得刚打开、还没轮询到就报"空闲"
  const sawDialog = useRef(false);
  useEffect(() => {
    if (dialogs.length > 0 || closed.length > 0) sawDialog.current = true;
    if (!sawDialog.current) return;
    if (dialogs.length === 0 && closed.length === 0) toParent({ type: "idle" });
  }, [dialogs.length, closed.length]);

  const active = dialogs[0];
  return (
    <div className="space-y-3">
      {error && <div className="rounded-lg bg-red-soft px-4 py-2.5 text-[13px] text-red">{error}</div>}
      {closed.map((d) => (
        <DialogView key={`c-${d.confirmation_id}`} dialog={d} onChange={replace} embedded={embed} />
      ))}
      {active ? (
        <>
          <DialogView key={active.confirmation_id} dialog={active} onChange={replace} embedded={embed} />
          {dialogs.length > 1 && (
            <div className="text-center text-[12px] text-ink-3">还有 {dialogs.length - 1} 个确认在排队，处理完这一个后显示。</div>
          )}
        </>
      ) : (
        closed.length === 0 && (
          <div className="rounded-xl border border-dashed border-ink-3/40 px-6 py-8 text-center">
            <div className="text-[14px] font-medium text-ink">没有待你确认的操作</div>
            <div className="mt-1.5 text-[12px] leading-relaxed text-ink-3">
              {embed
                ? "助手在聊天里提出需要确认的操作时，确认框会出现在这里。"
                : "保持这个窗口打开。助手在聊天里提出需要确认的操作时，确认框会出现在这里。"}
            </div>
          </div>
        )
      )}
    </div>
  );
}
