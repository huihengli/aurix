// 一键授权的回调页：澜台跳回来的地方。把授权码交给执行器兑换，再把结果交回确认应用。
// 这一页自己不保存任何会话：有 opener（聊天页弹窗）就交给它，没有才用 Cookie。
import { useEffect, useRef, useState } from "react";
import { Icon } from "@shared/Icon";
import { api, ApiError } from "./api";
import { sendConnectResult, takeCallbackParams, type ConnectResult } from "./connect";

const CLOSE_MS = 800;
const CANCELLED = "你已取消授权，没有任何令牌被签发。";

export function ConnectCallback() {
  const started = useRef(false);
  const [result, setResult] = useState<ConnectResult | null>(null);
  const opener = window.opener as Window | null;

  useEffect(() => {
    if (started.current) return; // 授权码只能用一次，绝不重发
    started.current = true;
    const finish = (r: ConnectResult) => {
      setResult(r);
      if (opener) {
        sendConnectResult(opener, r);
        if (r.ok) setTimeout(() => window.close(), CLOSE_MS);
      } else if (r.ok) location.replace("/ui/app/");
    };
    const params = takeCallbackParams();
    if (params === null) {
      finish({ ok: false, message: CANCELLED });
      return;
    }
    api.completeConnect({ ...params, cookie: opener === null }).then(
      (authorized) => finish({ ok: true, authorized }),
      (e: unknown) => finish({ ok: false, message: e instanceof ApiError ? e.message : "授权失败" }),
    );
  }, [opener]);

  return (
    <main className="flex min-h-full items-center justify-center bg-[#efece4] px-5 py-10">
      <div className="w-full max-w-[420px] rounded-2xl bg-paper p-6 text-center shadow-pop" role="status">
        {result === null ? (
          <div className="text-[14px] text-ink-2">正在向澜台核验授权…</div>
        ) : result.ok ? (
          <>
            <div className="mx-auto grid size-11 place-items-center rounded-full bg-green-soft text-green">
              <Icon name="check" size={22} strokeWidth={2.25} />
            </div>
            <div className="mt-3 text-[16px] font-semibold">授权成功</div>
            <div className="mt-1.5 text-[12.5px] text-ink-2">请回到 Aurix，这个窗口会自动关闭。</div>
          </>
        ) : (
          <>
            <div className="text-[16px] font-semibold">没有完成授权</div>
            <div className="mt-1.5 text-[12.5px] leading-relaxed text-ink-2">{result.message}</div>
            {opener ? (
              <button type="button" onClick={() => window.close()} className="mt-4 h-9 rounded-lg bg-frame px-4 text-[13px] font-medium text-white">
                关闭窗口
              </button>
            ) : (
              <a href="/ui/app/" className="mt-4 inline-block text-[13px] font-medium underline">
                返回授权接入
              </a>
            )}
          </>
        )}
      </div>
    </main>
  );
}
