// 授权接入页（docs/前端设计.md §5.3）。令牌输入框 type=password；提交时立刻清空输入框，
// 令牌只存在于这一次请求里：不写 localStorage、不放 URL、不进错误信息。
import { useState, type FormEvent } from "react";
import { bankClock } from "@shared/format";
import { api, ApiError, type Authorized } from "./api";

export function Authorize({ onDone }: { onDone: () => void }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [done, setDone] = useState<Authorized | null>(null);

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
      <div className="aurix-fade space-y-4">
        <div className="flex items-center gap-3">
          <div className="grid size-10 place-items-center rounded-full bg-green-soft text-lg text-green">✓</div>
          <div>
            <div className="text-[17px] font-semibold">授权成功</div>
            <div className="text-[13px] text-ink-2">确认框会出现在这个浏览器的确认窗口里。</div>
          </div>
        </div>
        <dl className="divide-y divide-line rounded-xl border border-line bg-surface text-[14px]">
          <div className="flex justify-between px-4 py-2.5">
            <dt className="text-ink-3">授权编号</dt>
            <dd className="m-0 font-mono">{done.grant_id}</dd>
          </div>
          <div className="flex justify-between px-4 py-2.5">
            <dt className="text-ink-3">有效期至（银行时间）</dt>
            <dd className="m-0 font-mono">{bankClock(done.expires_at)}</dd>
          </div>
          <div className="flex justify-between px-4 py-2.5">
            <dt className="text-ink-3">已恢复的挂起确认</dt>
            <dd className="m-0 font-mono">{done.resumed}</dd>
          </div>
        </dl>
        <div className="rounded-xl border-2 border-amber bg-amber-soft px-4 py-3">
          <div className="text-[13px] font-semibold text-[#6b4a10]">请记下审计公钥指纹（audit_key_id）</div>
          <div className="mt-1 font-mono text-[15px] break-all select-all">{done.audit_key_id}</div>
          <div className="mt-1 text-[12px] text-[#6b4a10]">用于事后核对审计没有被整段替换（审计回放页会显示同一个指纹）。</div>
        </div>
        <button type="button" onClick={onDone} className="h-11 w-full rounded-xl bg-frame text-[14px] font-semibold text-white">
          进入确认窗口
        </button>
      </div>
    );

  return (
    <form onSubmit={(e) => void submit(e)} className="space-y-4" autoComplete="off">
      <div className="rounded-xl border-2 border-red/30 bg-red-soft px-4 py-3 text-[13px] text-red">
        令牌不要发到聊天里。只在这个页面粘贴：执行器令牌只保存在确认执行器的内存中，Agent 令牌会转交给 Aurix 运行时。
      </div>
      <p className="text-[13px] leading-relaxed text-ink-2">
        请在澜台"助手授权"页签发两枚令牌，连同授权编号粘贴到下面。
      </p>
      <Field label="授权编号（grt_…）" name="grant_id" />
      <Field label="Agent 令牌（lt_a_…）" name="agent_token" secret />
      <Field label="执行器令牌（lt_x_…）" name="executor_token" secret />
      {error && (
        <div className="rounded-lg bg-red-soft px-4 py-2.5 text-[13px] text-red" role="alert">
          授权失败：{error}
        </div>
      )}
      <button type="submit" disabled={busy} className="h-11 w-full rounded-xl bg-frame text-[14px] font-semibold text-white disabled:opacity-60">
        {busy ? "正在向澜台核验…" : "完成授权"}
      </button>
    </form>
  );
}

function Field({ label, name, secret = false }: { label: string; name: string; secret?: boolean }) {
  return (
    <label className="block">
      <span className="text-[13px] font-medium">{label}</span>
      <input
        name={name}
        type={secret ? "password" : "text"}
        required
        autoComplete="off"
        spellCheck={false}
        className="mt-1.5 w-full rounded-lg border border-line-strong bg-paper px-3 py-2.5 font-mono text-[14px] outline-none focus:border-frame"
      />
    </label>
  );
}
