// 授权接入页（docs/前端设计.md §5.3）。令牌输入框 type=password；提交时立刻清空输入框，
// 令牌只存在于这一次请求里：不写 localStorage、不放 URL、不进错误信息。
// 成功后只把结果留在屏幕上几秒（授权编号、有效期、审计公钥指纹），然后自己淡出/关窗——
// 不提供"进入确认窗口"这类按钮：确认框会在真的有待确认操作时出现。
import { useEffect, useState, type FormEvent } from "react";
import { bankClock } from "@shared/format";
import { Icon } from "@shared/Icon";
import { api, ApiError, type Authorized } from "./api";

const DONE_LINGER_MS = 4000;

export function Authorize({ onDone, onAuthorized }: { onDone: () => void; onAuthorized?: () => void }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [done, setDone] = useState<Authorized | null>(null);

  // 成功后停几秒让用户看结果，然后交给外面（弹窗会自己收起）
  useEffect(() => {
    if (!done) return;
    const t = setTimeout(onDone, DONE_LINGER_MS);
    return () => clearTimeout(t);
  }, [done, onDone]);

  const submit = async (e: FormEvent<HTMLFormElement>) => {
    e.preventDefault();
    const formEl = e.currentTarget;
    const f = new FormData(formEl);
    const form = {
      grant_id: String(f.get("grant_id") ?? "").trim(),
      agent_token: String(f.get("agent_token") ?? "").trim(),
      executor_token: String(f.get("executor_token") ?? "").trim(),
    };
    formEl.reset(); // 先清空输入框，再发请求
    setBusy(true);
    setError(null);
    try {
      setDone(await api.authorize(form));
      // 告诉父页"这次是用户刚授权成功的"，它据此把弹窗收起来
      onAuthorized?.();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "授权失败");
    } finally {
      form.agent_token = "";
      form.executor_token = "";
      setBusy(false);
    }
  };

  if (done)
    return (
      <div className="aurix-fade space-y-3">
        <div className="flex items-center gap-2.5">
          <div className="grid size-9 shrink-0 place-items-center rounded-full bg-green-soft text-green">
            <Icon name="check" size={18} strokeWidth={2.25} />
          </div>
          <div>
            <div className="text-[15px] font-semibold">授权成功</div>
            <div className="text-[12px] text-ink-2">确认框会出现在这个浏览器的确认弹窗里。</div>
          </div>
        </div>
        <dl className="divide-y divide-line rounded-lg border border-line bg-surface text-[12.5px]">
          <div className="flex justify-between px-3 py-2">
            <dt className="text-ink-3">授权编号</dt>
            <dd className="m-0 font-mono">{done.grant_id}</dd>
          </div>
          <div className="flex justify-between px-3 py-2">
            <dt className="text-ink-3">有效期至（银行时间）</dt>
            <dd className="m-0 font-mono">{bankClock(done.expires_at)}</dd>
          </div>
          <div className="flex justify-between px-3 py-2">
            <dt className="text-ink-3">已恢复的挂起确认</dt>
            <dd className="m-0 font-mono">{done.resumed}</dd>
          </div>
        </dl>
        <div className="rounded-lg border border-amber/50 bg-amber-soft px-3 py-2.5">
          <div className="text-[12px] font-semibold text-[#6b4a10]">请记下审计公钥指纹（audit_key_id）</div>
          <div className="mt-1 font-mono text-[13px] break-all select-all">{done.audit_key_id}</div>
          <div className="mt-1 text-[11px] leading-relaxed text-[#6b4a10]">
            用于事后核对审计没有被整段替换（审计回放页会显示同一个指纹）。
          </div>
        </div>
        <div className="text-center text-[11px] text-ink-3">窗口即将自动关闭；需要确认的操作会在聊天里出现时再弹出来。</div>
      </div>
    );

  return (
    <form onSubmit={(e) => void submit(e)} className="space-y-3.5" autoComplete="off">
      <div className="rounded-lg border border-red/25 bg-red-soft/70 px-3 py-2 text-[11.5px] leading-relaxed text-red">
        令牌不要发到聊天里。只在这个页面粘贴：执行器令牌只保存在确认执行器的内存中，Agent 令牌会转交给 Aurix 运行时。
      </div>
      <p className="text-[12px] leading-relaxed text-ink-2">请在澜台"助手授权"页签发两枚令牌，连同授权编号粘贴到下面。</p>
      <Field label="授权编号（grt_…）" name="grant_id" />
      <Field label="Agent 令牌（lt_a_…）" name="agent_token" secret />
      <Field label="执行器令牌（lt_x_…）" name="executor_token" secret />
      {error && (
        <div className="rounded-lg bg-red-soft px-3 py-2 text-[12px] text-red" role="alert">
          授权失败：{error}
        </div>
      )}
      <button type="submit" disabled={busy} className="h-10 w-full rounded-lg bg-frame text-[13.5px] font-semibold text-white transition-opacity disabled:opacity-60">
        {busy ? "正在向澜台核验…" : "完成授权"}
      </button>
    </form>
  );
}

function Field({ label, name, secret = false }: { label: string; name: string; secret?: boolean }) {
  return (
    <label className="block">
      <span className="text-[12px] font-medium text-ink-2">{label}</span>
      <input
        name={name}
        type={secret ? "password" : "text"}
        required
        autoComplete="off"
        spellCheck={false}
        className="mt-1 h-9 w-full rounded-lg border border-line-strong bg-paper px-2.5 font-mono text-[13px] outline-none transition-colors focus:border-frame"
      />
    </label>
  );
}
