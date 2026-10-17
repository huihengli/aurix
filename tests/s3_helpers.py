"""S3 测试共用的会话构造：一套与澜台种子数据一致的已知 ID、余额与用户原话。"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from aurix_agent.bank import IdRegistry, OperationView, PendingOperations
from aurix_agent.ingress.pipeline import ingest_text
from aurix_agent.plan import Plan, PlanContext, ValidationResult, parse_plan, validate_plan
from aurix_agent.policy import CircuitBreaker, DailyBaseline, RetryBanLedger
from aurix_agent.provenance import ProvenanceContext
from aurix_agent.refs import RefSource, RefVault
from aurix_agent.reserve import ReservationLedger
from aurix_common.clock import FixedClock

TZ = timezone(timedelta(hours=1))
NOW = datetime(2026, 10, 15, 10, 0, tzinfo=TZ)
ACCT = "6217000040003456"

SEED: dict[str, Any] = {
    "list_accounts": [{"id": "acc_001"}, {"id": "acc_002"}],
    "list_payees": [
        {"id": "pye_001", "name": "李四", "account_no_masked": "****1234"},
        {"id": "pye_002", "name": "王五", "account_no_masked": "****5678"},
    ],
    "list_cards": [
        {"id": "crd_001", "account_id": "acc_001", "status": "active"},
        {"id": "crd_002", "account_id": "acc_002", "status": "lost"},
    ],
    "list_merchants": [{"id": "mch_flower"}, {"id": "mch_cake"}],
    "list_wealth_products": [{"id": "wp_mix"}, {"id": "wp_growth"}],
}


class Session:
    """一个会话的确定性状态；`say` 模拟用户发言（经过 ingress 的引用替换）。"""

    def __init__(self, *, balance: str = "50800.00", turn: int = 1) -> None:
        self.clock = FixedClock(NOW)
        self.vault = RefVault(self.clock)
        self.ids = IdRegistry()
        for tool, data in SEED.items():
            self.ids.register_response(tool, data)
        self.provenance = ProvenanceContext(self.ids)
        self.provenance.observe_tool_result("list_payees", SEED["list_payees"])
        self.ledger = ReservationLedger(self.clock)
        self.pending = PendingOperations()
        self.retry_ban = RetryBanLedger()
        self.breaker = CircuitBreaker(self.clock)
        self.turn = turn
        self.ctx = PlanContext(
            clock=self.clock,
            vault=self.vault,
            provenance=self.provenance,
            ledger=self.ledger,
            pending=self.pending,
            retry_ban=self.retry_ban,
            breaker=self.breaker,
            baseline=self.baseline(),
            balances={"acc_001": Decimal(balance), "acc_002": Decimal("120000.00")},
            card_accounts={"crd_001": "acc_001", "crd_002": "acc_002"},
            card_status={"crd_001": "active", "crd_002": "lost"},
            risk_profile_status="valid",
        )

    def baseline(self, transferred: str = "0.00", merchant: str = "0.00") -> DailyBaseline:
        return DailyBaseline(Decimal(transferred), Decimal(merchant), self.clock.now())

    def say(self, text: str) -> str:
        replaced = ingest_text(text, self.vault, source=RefSource.USER, turn=self.turn).text
        self.provenance.observe_user_text(replaced, self.turn)
        self.turn += 1
        return replaced

    def plan(self, *nodes: Mapping[str, Any], plan_id: str = "pln_test") -> Plan:
        return parse_plan({"goal": "测试", "nodes": list(nodes)}, plan_id=plan_id, turn=self.turn)

    def validate(self, *nodes: Mapping[str, Any]) -> ValidationResult:
        return validate_plan(self.plan(*nodes), self.ctx)

    def add_pending(self, op_id: str, tool: str, amount: str, status: str = "PREPARED") -> None:
        view = OperationView.model_validate(
            {
                "operation_id": op_id,
                "type": "transfer",
                "status": status,
                "risk": {"level": "low", "required_action": "confirm", "reasons": []},
                "expires_at": (NOW + timedelta(minutes=5)).isoformat(),
                "created_at": NOW.isoformat(),
            }
        )
        self.pending.record_prepared(
            tool,
            view,
            idempotency_key="k-" + op_id,
            args_hash="h",
            step_up=None,
            amount=Decimal(amount),
        )


def transfer(nid: str, amount: str, payee: str = "pye_001", **extra: Any) -> dict[str, Any]:
    return {
        "id": nid,
        "tool": "prepare_transfer",
        "args": {"from_account_id": "acc_001", "payee_id": payee, "amount": amount},
        **extra,
    }


def codes(result: ValidationResult) -> set[str]:
    return {i.code for i in result.issues}
