"""会话与计划状态的持久化（`docs/Agent详细设计.md` §2.1）：运行时重启后挂起的计划能恢复。

- 一个会话一行：会话快照整体序列化后用 Fernet 加密（`NodeRun.bank_args`、户名等都在密文里），
  Ref Vault 交给 `EncryptedVaultStore` 存在同一个库里，与快照用同一把 `REF_VAULT_KEY`；
- 不落盘：令牌（含 `plan_approval` 放行凭证）、验证码（入口已打码）、余额（`balances`、
  日累计基线、查询节点的结果、余额类金额来源），恢复后按需重新查询；
- 生命周期与 Ref Vault 一致：自首次保存起 24 小时（银行时钟），会话结束或换了用户时删除；
- 恢复时把"进行中"的状态收敛成挂起：已 prepare 的节点改为等确认（`AWAIT_BANK_UI`，
  事件同步或用户说"继续"推进），尚未 prepare 的节点回到 `PENDING`，确认框一律视为已关闭。

密钥未配置时运行时用进程内临时密钥：重启后旧快照无法解密，按不存在处理（与 Ref Vault 相同）。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet, InvalidToken

from aurix_agent.bank.models import RequiredAction
from aurix_agent.confirm_client import Expected
from aurix_agent.graph.history import base_id_of
from aurix_agent.graph.state import (
    NodeRun,
    NodeStatus,
    PlanRun,
    PlanStatus,
    SessionState,
    SuspendReason,
    Turn,
)
from aurix_agent.plan import Plan, ValidatedPlan
from aurix_agent.plan.validator import NodeDecision
from aurix_agent.policy import ConfirmKind, CumulativeBreakdown, Tier, tool_meta
from aurix_agent.refs import EncryptedVaultStore, RefRepair, RefVault, RepairKind
from aurix_agent.refs.store import DEFAULT_TTL
from aurix_common.clock import Clock

FORMAT = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS session_state (
    session_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    resumable INTEGER NOT NULL,
    blob BLOB NOT NULL
)
"""

# 进行中（重启时必然被打断）的计划状态
_IN_FLIGHT = frozenset(
    {
        PlanStatus.VALIDATED,
        PlanStatus.AWAIT_PLAN_APPROVAL,
        PlanStatus.RUNNING,
        PlanStatus.AWAIT_CONFIRM,
    }
)


def _utc(t: datetime) -> str:
    return t.astimezone(UTC).isoformat()


def _json_default(v: object) -> str:
    if isinstance(v, Decimal):
        return str(v)
    if isinstance(v, datetime | date):
        return v.isoformat()
    raise TypeError(f"无法序列化的类型：{type(v).__name__}")


def _is_write(tool: str) -> bool:
    meta = tool_meta(tool)
    return meta is None or meta.is_write


# ======================================================================
# 编解码
# ======================================================================


def _dump_decision(d: NodeDecision) -> dict[str, Any]:
    return {
        "node_id": d.node_id,
        "tool": d.tool,
        "tier": d.tier.value,
        "required": d.required.value if d.required else None,
        "step_up": d.step_up,
        "confirm": d.confirm.value,
        "irreversible": d.irreversible,
        "deferred": list(d.deferred),
        "for_each_count": d.for_each_count,
        "ref_tails": dict(d.ref_tails),
        "repairs": [[r.field, r.ref_id, r.kind.value] for r in d.repairs],
        "bank_args": dict(d.bank_args),
    }


def _load_decision(d: dict[str, Any]) -> NodeDecision:
    return NodeDecision(
        node_id=d["node_id"],
        tool=d["tool"],
        tier=Tier(d["tier"]),
        required=RequiredAction(d["required"]) if d["required"] else None,
        step_up=d["step_up"],
        confirm=ConfirmKind(d["confirm"]),
        irreversible=bool(d["irreversible"]),
        deferred=tuple(d["deferred"]),
        for_each_count=d["for_each_count"],
        ref_tails=dict(d["ref_tails"]),
        repairs=tuple(RefRepair(f, r, RepairKind(k)) for f, r, k in d["repairs"]),
        bank_args=dict(d["bank_args"]),
    )


def _dump_validated(v: ValidatedPlan) -> dict[str, Any]:
    c = v.cumulative
    return {
        "plan": v.plan.model_dump(mode="json", by_alias=True),
        "order": list(v.order),
        "decisions": {k: _dump_decision(d) for k, d in v.decisions.items()},
        "cumulative": None
        if c is None
        else [
            str(c.transferred_out_today),
            str(c.merchant_paid_today),
            str(c.pending),
            str(c.plan),
            str(c.pending_elsewhere),  # 旧快照只有前四项，按位置恢复时取默认 0
        ],
        "plan_hash": v.plan_hash,
        "needs_plan_approval": v.needs_plan_approval,
    }


def _load_validated(d: dict[str, Any]) -> ValidatedPlan:
    c = d["cumulative"]
    return ValidatedPlan(
        plan=Plan.model_validate(d["plan"]),
        order=tuple(d["order"]),
        decisions={k: _load_decision(x) for k, x in d["decisions"].items()},
        cumulative=None if c is None else CumulativeBreakdown(*(Decimal(x) for x in c)),
        plan_hash=d["plan_hash"],
        needs_plan_approval=bool(d["needs_plan_approval"]),
    )


def _dump_node(nr: NodeRun) -> dict[str, Any]:
    return {
        "key": nr.key,
        "node_id": nr.node_id,
        "tool": nr.tool,
        "index": nr.index,
        "status": nr.status.value,
        "attempt": nr.attempt,
        "tier": nr.tier,
        "operation_id": nr.operation_id,
        "confirm_url": nr.confirm_url,
        "outcome": nr.outcome,
        "code": nr.code,
        "message": nr.message,
        "reasons": nr.reasons,
        # 查询节点的结果可能含余额：不落盘，恢复后重新查询
        "result": nr.result if _is_write(nr.tool) else None,
        "changed": nr.changed,
        "display": nr.display,
        "bank_args": nr.bank_args,
        "expected": nr.expected.model_dump(mode="json") if nr.expected else None,
    }


def _load_node(d: dict[str, Any]) -> NodeRun:
    return NodeRun(
        key=d["key"],
        node_id=d["node_id"],
        tool=d["tool"],
        index=d["index"],
        status=NodeStatus(d["status"]),
        attempt=int(d["attempt"]),
        tier=d["tier"],
        operation_id=d["operation_id"],
        confirm_url=d["confirm_url"],
        outcome=d["outcome"],
        code=d["code"],
        message=d["message"],
        reasons=list(d["reasons"]),
        result=d["result"],
        changed=d["changed"],
        display=dict(d["display"]),
        bank_args=dict(d["bank_args"]),
        expected=Expected.model_validate(d["expected"]) if d["expected"] else None,
    )


def _dump_run(run: PlanRun) -> dict[str, Any]:
    query_nodes = {nr.node_id for nr in run.nodes.values() if not _is_write(nr.tool)}
    return {
        "validated": _dump_validated(run.validated),
        "trace_id": run.trace_id,
        "turn": run.turn,
        "user_text": run.user_text,
        "status": run.status.value,
        "nodes": [_dump_node(nr) for nr in run.nodes.values()],
        "outputs": {k: v for k, v in run.outputs.items() if k not in query_nodes},
        # plan_token（放行凭证）与 open_confirmation 不落盘：重启后确认框视为已关闭
        "approval_outcome": run.approval_outcome,
        "suspend_reason": run.suspend_reason.value if run.suspend_reason else None,
        "cancel_requested": run.cancel_requested,
    }


def _load_run(d: dict[str, Any]) -> PlanRun:
    reason = d["suspend_reason"]
    run = PlanRun(
        validated=_load_validated(d["validated"]),
        trace_id=d["trace_id"],
        turn=int(d["turn"]),
        user_text=d["user_text"],
        status=PlanStatus(d["status"]),
        outputs=dict(d["outputs"]),
        approval_outcome=d["approval_outcome"],
        suspend_reason=SuspendReason(reason) if reason else None,
        cancel_requested=bool(d["cancel_requested"]),
    )
    for x in d["nodes"]:
        nr = _load_node(x)
        run.nodes[nr.key] = nr
    return run


def settle_interrupted(run: PlanRun) -> None:
    """重启打断了进行中的计划：收敛成挂起，等事件同步或用户说"继续"。

    - 已 prepare（有 operation_id）的节点 → `AWAIT_BANK_UI`：澜台上的操作还在，用户可以在澜台
      确认中心或（执行器仍在时）原确认框里处理，事件同步按澜台终态推进；"继续"时先查澜台状态；
    - 还没 prepare 的节点 → `PENDING`：恢复时重新复核、重新 prepare（同一节点编号 → 同一幂等键，
      重启前已到达澜台的 prepare 会被幂等重放成同一笔操作）；
    - 查询节点 → `PENDING`：结果没有落盘，恢复时重新查询。
    """
    if run.status.terminal:
        return
    for nr in run.nodes.values():
        if not _is_write(nr.tool) and nr.status is NodeStatus.DONE:
            nr.status = NodeStatus.PENDING
            nr.result = None
            run.outputs.pop(nr.node_id, None)
    if run.status not in _IN_FLIGHT:
        return
    for nr in run.nodes.values():
        if nr.status in (NodeStatus.PREPARED, NodeStatus.CONFIRMING):
            nr.status = NodeStatus.AWAIT_BANK_UI if nr.operation_id else NodeStatus.PENDING
    run.status = PlanStatus.SUSPENDED
    run.suspend_reason = SuspendReason.INTERRUPTED


def dump_session(st: SessionState) -> dict[str, Any]:
    """会话快照（明文，只交给 `SessionStore` 加密后落盘）。Ref Vault 单独存。"""
    return {
        "format": FORMAT,
        "session_id": st.session_id,
        "user_id": st.user_id,
        "turn": st.turn,
        "history": [[t.user, t.assistant, t.plan, t.trace_id] for t in st.history],
        "ids": st.ids.to_payload(),
        "pending": st.pending.to_payload(),
        "names": st.provenance.names.to_payload(),
        "amounts": st.provenance.amounts.to_payload(),
        "retry_ban": st.retry_ban.to_payload(),
        "breaker": st.cb.to_payload(),
        "profile": st.profile,
        "accounts": st.accounts,  # 网关登记时已去掉余额字段
        "payees": st.payees,
        "cards": st.cards,
        "merchants": st.merchants,
        "risk_profile_status": st.risk_profile_status,
        "wealth_names": st.wealth.names,  # 产品 / 持仓 ID → 产品名（P7 用），不含金额
        "reservation_ids_seen": sorted(st.reservation_ids_seen),
        "trigger_ids_seen": sorted(st.trigger_ids_seen),
        "fraud_suspected": st.fraud_suspected,
        "bootstrapped": st.bootstrapped,
        "active_run": _dump_run(st.active_run) if st.active_run else None,
        "last_run": _dump_run(st.last_run) if st.last_run else None,
        "event_cursor": st.event_cursor,
        "handoff_ticket": st.handoff_ticket,
        "locked_notified": st.locked_notified,
    }


def restore_session(st: SessionState, payload: dict[str, Any]) -> None:
    """把快照恢复进一个新建的会话状态（就地：登记表与 BankClient 共用）。"""
    if payload.get("format") != FORMAT:
        raise ValueError("会话快照格式不兼容")
    st.turn = int(payload["turn"])
    # 更早的快照只有 [用户, 助手] 两项，之后加了计划轮与 trace
    st.history = [
        Turn(h[0], h[1], h[2] if len(h) > 2 else None, h[3] if len(h) > 3 else None)
        for h in payload["history"]
    ]
    st.ids.load_payload(payload["ids"])
    st.pending.load_payload(payload["pending"])
    st.provenance.names.load_payload(payload["names"])
    st.provenance.amounts.load_payload(payload["amounts"])
    st.retry_ban.load_payload(payload["retry_ban"])
    st.cb.load_payload(payload["breaker"])
    st.profile = dict(payload["profile"])
    st.accounts = dict(payload["accounts"])
    st.payees = dict(payload["payees"])
    st.cards = dict(payload["cards"])
    st.merchants = dict(payload["merchants"])
    st.risk_profile_status = payload["risk_profile_status"]
    st.wealth.names = dict(payload.get("wealth_names") or {})
    st.reservation_ids_seen = set(payload["reservation_ids_seen"])
    st.trigger_ids_seen = set(payload.get("trigger_ids_seen") or [])
    st.fraud_suspected = bool(payload["fraud_suspected"])
    st.bootstrapped = bool(payload["bootstrapped"])
    st.balances = {}
    st.baseline = None
    st.active_run = _load_run(payload["active_run"]) if payload["active_run"] else None
    st.last_run = _load_run(payload["last_run"]) if payload["last_run"] else None
    if st.active_run is not None:
        settle_interrupted(st.active_run)
    st.event_cursor = int(payload["event_cursor"])
    st.handoff_ticket = payload["handoff_ticket"]
    st.locked_notified = bool(payload["locked_notified"])


# ======================================================================
# 存储
# ======================================================================


class SessionStore:
    """`DATA_DIR/sessions.sqlite3`：会话快照（Fernet 密文）+ Ref Vault（`EncryptedVaultStore`）。"""

    def __init__(
        self,
        path: str | Path,
        key: bytes,
        clock: Clock,
        ttl: timedelta = DEFAULT_TTL,
    ) -> None:
        self._fernet = Fernet(key)
        self._clock = clock
        self._ttl = ttl
        self.vaults = EncryptedVaultStore(path, key, clock, ttl)
        self._db = sqlite3.connect(str(path), check_same_thread=False)
        self._db.execute(_SCHEMA)
        self._db.commit()

    def close(self) -> None:
        self._db.close()
        self.vaults.close()

    def save(self, st: SessionState) -> None:
        now = self._clock.now()
        raw = json.dumps(dump_session(st), ensure_ascii=False, default=_json_default)
        blob = self._fernet.encrypt(raw.encode("utf-8"))
        row = self._db.execute(
            "SELECT created_at FROM session_state WHERE session_id = ?", (st.session_id,)
        ).fetchone()
        created = datetime.fromisoformat(row[0]) if row else now
        resumable = st.active_run is not None and not st.active_run.status.terminal
        self._db.execute(
            "INSERT OR REPLACE INTO session_state"
            " (session_id, user_id, created_at, expires_at, resumable, blob)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (
                st.session_id,
                st.user_id,
                _utc(created),
                _utc(created + self._ttl),
                int(resumable),
                blob,
            ),
        )
        self._db.commit()
        self.vaults.save(st.session_id, st.vault)

    def load(self, session_id: str, user_id: str) -> tuple[dict[str, Any], RefVault] | None:
        """取回快照与 Ref Vault；过期、换了用户、密钥不对或 Vault 已丢失时清掉并返回 None。"""
        row = self._db.execute(
            "SELECT user_id, expires_at, blob FROM session_state WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if row is None:
            return None
        if row[0] != user_id or self._clock.now() >= datetime.fromisoformat(row[1]):
            self.delete(session_id)
            return None
        try:
            payload = json.loads(self._fernet.decrypt(row[2]))
        except InvalidToken:
            self.delete(session_id)
            return None
        vault = self.vaults.load(session_id)
        if vault is None:  # 没有 Vault，计划里的引用无法解析：整个快照作废
            self.delete(session_id)
            return None
        return payload, vault

    def resumable(self, user_id: str) -> list[str]:
        """有未结束计划的会话（启动后要恢复它们，事件同步才能推进）。"""
        rows = self._db.execute(
            "SELECT session_id FROM session_state"
            " WHERE user_id = ? AND resumable = 1 AND expires_at > ? ORDER BY created_at",
            (user_id, _utc(self._clock.now())),
        ).fetchall()
        return [str(r[0]) for r in rows]

    def has_state(self, user_id: str, base_id: str) -> bool:
        """这段对话的运行状态是否还在（决定聊天页能不能"接着聊"，见 `graph/history.py`）。

        只读检查，不顺手删过期行：历史保留 3 天，快照只保留 24 小时，超过后者就只能回看，
        但那不影响历史本身。会话编号可能带 `-g{代数}`，按 `base_id_of` 归一后再比。
        """
        rows = self._db.execute(
            "SELECT session_id FROM session_state WHERE user_id = ? AND expires_at > ?",
            (user_id, _utc(self._clock.now())),
        ).fetchall()
        return any(base_id_of(str(sid)) == base_id for (sid,) in rows)

    def delete(self, session_id: str) -> None:
        self._db.execute("DELETE FROM session_state WHERE session_id = ?", (session_id,))
        self._db.commit()
        self.vaults.delete(session_id)

    def delete_other_users(self, user_id: str) -> int:
        """换了用户的授权：旧用户的会话一律不能再用。"""
        rows = self._db.execute(
            "SELECT session_id FROM session_state WHERE user_id != ?", (user_id,)
        ).fetchall()
        for (sid,) in rows:
            self.delete(str(sid))
        return len(rows)

    def purge_expired(self) -> int:
        cur = self._db.execute(
            "DELETE FROM session_state WHERE expires_at <= ?", (_utc(self._clock.now()),)
        )
        self._db.commit()
        self.vaults.purge_expired()
        return cur.rowcount
