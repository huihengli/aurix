// 历史对话抽屉（docs/前端设计.md §5.7）：列最近几段对话，点一段就切过去回看。
// 只读：这里没有删除、没有"重放操作"，也没有任何确认入口；对话内容不在浏览器里另存一份。
import { AnimatePresence, motion } from "motion/react";
import { bankClock } from "@shared/format";
import { ease, spring } from "@shared/motion";
import { useChat } from "../store";

/** 银行时区下的 "MM-DD"（不换算到浏览器时区）。 */
function dayOf(iso: string): string {
  return bankClock(iso).slice(0, 5);
}

function Item({ id, summary, at, turns, current, canContinue, disabled, onPick }: {
  id: string;
  summary: string;
  at: string;
  turns: number;
  current: boolean;
  canContinue: boolean;
  disabled: boolean;
  onPick: () => void;
}) {
  return (
    <motion.button
      type="button"
      whileTap={{ scale: 0.99 }}
      transition={spring.snappy}
      disabled={disabled}
      onClick={onPick}
      title={id}
      className={`block w-full rounded-xl border px-3 py-2.5 text-left transition-colors ${
        current
          ? "border-brand/40 bg-brand-soft/60"
          : "border-line bg-surface hover:border-brand/30 hover:bg-canvas"
      } disabled:opacity-50`}
    >
      <div className="flex items-baseline gap-2">
        <span className="min-w-0 flex-1 truncate text-[13px] font-medium text-ink">
          {summary || "（这段对话没有留下文字）"}
        </span>
        <span className="shrink-0 font-mono text-[11px] tabular-nums text-ink-3">
          {bankClock(at, false)}
        </span>
      </div>
      <div className="mt-1 flex items-center gap-2 text-[11px] text-ink-3">
        <span>{dayOf(at)}</span>
        <span>·</span>
        <span>{turns} 轮</span>
        {current && <span className="text-brand-ink">· 当前</span>}
        {!current && !canContinue && <span className="text-yellow">· 仅回看</span>}
      </div>
    </motion.button>
  );
}

export function HistoryPanel() {
  const open = useChat((s) => s.historyOpen);
  const closeHistory = useChat((s) => s.closeHistory);
  const conversations = useChat((s) => s.conversations);
  const error = useChat((s) => s.conversationsError);
  const sessionId = useChat((s) => s.sessionId);
  const authorized = useChat((s) => s.status?.authorized ?? false);
  const pending = useChat((s) => s.pending);
  const openConversation = useChat((s) => s.openConversation);
  const newConversation = useChat((s) => s.newConversation);
  const openConfirmModal = useChat((s) => s.openConfirmModal);

  // AnimatePresence 只认带 key 的单个 motion 子元素。用 Fragment 包遮罩和抽屉时，
  // 退场动画永远不会结束：关掉之后这套节点一直留在页面上，而遮罩是 fixed inset-0，
  // 于是页面上任何一次点击都落在遮罩上——看起来就是"点哪儿都会打开历史对话"。
  return (
    <AnimatePresence>
      {open && (
        <motion.div
          key="history"
          initial={{ opacity: 0 }}
          animate={{ opacity: 1 }}
          exit={{ opacity: 0 }}
          transition={{ duration: 0.16, ease: ease.out }}
          className="fixed inset-0 z-30 bg-ink/20"
          // 只有点在自己身上（抽屉外面）才关，而且只关不开：关门动画期间再点几下也还是关
          onClick={(e) => {
            if (e.target === e.currentTarget) closeHistory();
          }}
        >
          <motion.aside
            initial={{ x: -340 }}
            animate={{ x: 0 }}
            transition={spring.soft}
            className="flex h-full w-[340px] flex-col border-r border-line bg-surface shadow-pop"
          >
            <div className="flex items-center gap-2 border-b border-line px-4 py-3">
              <div className="min-w-0 flex-1">
                <div className="text-[14px] font-semibold">历史对话</div>
                <div className="text-[11px] text-ink-3">只在本机保留 3 天</div>
              </div>
              <button
                type="button"
                onClick={() => void newConversation()}
                disabled={!!pending}
                className="rounded-lg border border-line px-2.5 py-1.5 text-[12px] hover:bg-canvas disabled:opacity-40"
              >
                ＋ 新对话
              </button>
              <button
                type="button"
                onClick={closeHistory}
                className="rounded-lg px-2 py-1.5 text-[13px] text-ink-3 hover:bg-canvas"
                aria-label="关闭"
              >
                ✕
              </button>
            </div>

            <div className="flex-1 space-y-1.5 overflow-y-auto px-3 py-3">
              {error && (
                <div className="rounded-xl border border-yellow/30 bg-yellow-soft px-3 py-2 text-[12px] text-yellow">
                  暂时读不到历史：运行时没启动，或还没完成授权接入。
                </div>
              )}
              {!error && !authorized && (
                <div className="rounded-xl border border-yellow/30 bg-yellow-soft px-3 py-2 text-[12px] leading-relaxed text-yellow">
                  历史按用户保存。完成授权接入后才会显示。
                  <button
                    type="button"
                    onClick={() => {
                      closeHistory();
                      openConfirmModal("authorize");
                    }}
                    className="ml-1 underline underline-offset-2"
                  >
                    去授权
                  </button>
                </div>
              )}
              {!error && authorized && conversations.length === 0 && (
                <div className="px-1 py-6 text-center text-[12px] text-ink-3">
                  还没有历史对话。
                </div>
              )}
              {conversations.map((c) => (
                <Item
                  key={c.session_id}
                  id={c.session_id}
                  summary={c.summary}
                  at={c.updated_at}
                  turns={c.turns}
                  current={c.session_id === sessionId}
                  canContinue={c.can_continue}
                  disabled={!!pending}
                  onPick={() => void openConversation(c.session_id)}
                />
              ))}
            </div>

            <div className="border-t border-line px-4 py-3 text-[11px] leading-relaxed text-ink-3">
              回看只显示当时发生过的事，不会重放任何操作，也没有可以点的确认。
              超过 24 小时的对话只能回看：接着聊等于开始一段新对话。
            </div>
          </motion.aside>
        </motion.div>
      )}
    </AnimatePresence>
  );
}
