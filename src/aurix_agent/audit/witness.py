"""请确认执行器见证运行时审计链头（审计三层防护的第二层），并保存外部锚定（第三层）。

运行时自己的审计链在运行时进程里：运行时一旦被攻破，就能把整条链改写后重算哈希。
定期把（序号, 链头哈希）报给执行器，执行器记下并用本进程私钥签检查点；事后拿执行器审计
逐条对照（`python -m aurix_executor.verify_audit`），已被见证的那段历史就改不了。

每次见证的回执里有执行器的公钥指纹与检查点哈希。编排把它们放进计划结果与审计回放接口，
用户 / 评委记下后可用 `verify_audit --key-id … --checkpoint …` 核对：整段替换执行器审计
（换新密钥重造）时指纹对不上，截掉记下的检查点时文件里找不到它。

调用时机由编排决定：每轮对话结束、计划执行完、以及每写满 `every` 条。
执行器不可用时不影响业务，只是这段暂时没被见证，下次再补。
"""

from __future__ import annotations

from aurix_agent.audit.log import AuditLog
from aurix_agent.confirm_client.client import ConfirmClient
from aurix_agent.confirm_client.models import WitnessReceipt


class AuditWitness:
    def __init__(self, log: AuditLog, client: ConfirmClient, *, every: int = 20) -> None:
        self._log = log
        self._client = client
        self._every = every
        self.last_witnessed = 0
        self.last_receipt: WitnessReceipt | None = None

    async def maybe_witness(self) -> bool:
        """距上次见证已写满 `every` 条才报。返回这次是否成功见证。"""
        if self._log.size - self.last_witnessed < self._every:
            return False
        return await self.witness_now()

    async def witness_now(self) -> bool:
        seq = self._log.size
        if seq == 0 or seq <= self.last_witnessed:
            return False
        receipt = await self._client.witness_audit(seq, self._log.head)
        if receipt is None:
            return False
        self.last_witnessed = seq
        self.last_receipt = receipt
        return True

    def anchor(self) -> dict[str, str | int | None]:
        """外部锚定：给用户记下的值。还没见证成功过时只有运行时自己的链头。"""
        r = self.last_receipt
        return {
            "runtime_seq": self.last_witnessed or None,
            "executor_key_id": r.key_id if r else None,
            "checkpoint_seq": r.checkpoint_seq if r else None,
            "checkpoint_hash": r.checkpoint_hash if r else None,
        }
