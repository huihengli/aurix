"""对话历史的加密存储（`graph/history.py`）：

- 写入的是渲染后的文字，读回来一字不差；
- 库里没有明文：整行 Fernet 加密，摘要也只存在密文里；
- 生命周期：自最近一轮起 3 天（银行时钟），换用户立即删除；
- 容量上限：每段 200 轮、每个用户 20 段，超出删最旧的；
- 密钥换了或记录损坏时跳过而不是崩。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from aurix_agent.graph.history import (
    HISTORY_TTL,
    MAX_CONVERSATIONS,
    MAX_TURNS,
    HistoryStore,
    base_id_of,
)
from aurix_agent.refs import new_key
from aurix_common.clock import FixedClock

TZ = timezone(timedelta(hours=1))
USER = "usr_001"
OTHER = "usr_002"


@pytest.fixture
def clock() -> FixedClock:
    return FixedClock(datetime(2026, 10, 15, 10, 0, tzinfo=TZ))


def make(tmp_path: Path, clock: FixedClock, key: bytes | None = None) -> HistoryStore:
    return HistoryStore(tmp_path / "history.sqlite3", key or new_key(), clock)


def turn(
    store: HistoryStore, sid: str = "web_1", n: int = 1, user: str = "给李四转 200 元"
) -> None:
    store.append(
        session_id=sid,
        user_id=USER,
        user=user,
        assistant="已受理：给尾号 1234 的李四转 200.00 元。",
        trace_id=f"trc_000{n}",
        kind="final",
    )


# ---------------- 往返 ----------------


def test_fallback_mark_roundtrip_and_default_to_false(tmp_path: Path, clock: FixedClock) -> None:
    store = make(tmp_path, clock)
    try:
        turn(store)  # 没有标记（旧记录同理）
        store.append(
            session_id="web_1",
            user_id=USER,
            user="看看余额",
            assistant="抱歉",
            fallback=True,
        )
        assert [t["fallback"] for t in store.turns("web_1", USER)] == [False, True]
    finally:
        store.close()


def test_roundtrip(tmp_path: Path, clock: FixedClock) -> None:
    store = make(tmp_path, clock)
    try:
        turn(store, n=1)
        turn(store, n=2, user="那余额还剩多少")
        convs = store.conversations(USER)
        assert len(convs) == 1
        assert convs[0]["session_id"] == "web_1"
        assert convs[0]["turns"] == 2
        assert convs[0]["summary"] == "给李四转 200 元"
        assert convs[0]["updated_at"].startswith("2026-10-15T")

        turns = store.turns("web_1", USER)
        assert [t["user"] for t in turns] == ["给李四转 200 元", "那余额还剩多少"]
        assert turns[0]["trace_id"] == "trc_0001" and turns[1]["trace_id"] == "trc_0002"
        assert turns[0]["kind"] == "final"
        assert turns[0]["assistant"].startswith("已受理")
        assert turns[0]["seq"] < turns[1]["seq"]
    finally:
        store.close()


def test_plan_and_options_roundtrip(tmp_path: Path, clock: FixedClock) -> None:
    store = make(tmp_path, clock)
    try:
        view = {
            "plan_id": "pln_1",
            "status": "SUCCEEDED",
            "max_tier": "yellow",
            "needs_plan_approval": False,
            "order": ["n1"],
            "nodes": [
                {
                    "id": "n1",
                    "tool": "transfer",
                    "depends_on": [],
                    "fund_from": None,
                    "for_each": False,
                    "tier": "yellow",
                    "required": "CONFIRM",
                    "step_up": None,
                    "confirm": "CONFIRM",
                    "irreversible": True,
                    "runs": [{"key": "r1", "status": "DONE", "display": {"金额": "200.00 元"}}],
                }
            ],
            "cumulative": {
                "before": "0.00",
                "plan": "200.00",
                "after": "200.00",
                "threshold": "1000.00",
                "red": False,
            },
        }
        store.append(
            session_id="web_1",
            user_id=USER,
            user="转 200 给李四",
            assistant="计划已执行：转账 200.00 元。",
            trace_id="trc_x",
            kind="plan",
            options=["再来一次", "看看余额"],
            plan={"plan_id": "pln_1", "status": "SUCCEEDED", "max_tier": "yellow"},
            plan_view=view,
        )
        t = store.turns("web_1", USER)[0]
        assert t["options"] == ["再来一次", "看看余额"]
        assert t["plan"] == {"plan_id": "pln_1", "status": "SUCCEEDED", "max_tier": "yellow"}
        assert t["plan_view"] == view
        assert t["plan_view"]["nodes"][0]["runs"][0]["display"] == {"金额": "200.00 元"}
    finally:
        store.close()


def test_conversations_sorted_by_recent_activity(tmp_path: Path, clock: FixedClock) -> None:
    store = make(tmp_path, clock)
    try:
        turn(store, sid="web_a", n=1, user="第一段")
        clock.advance(timedelta(minutes=5))
        turn(store, sid="web_b", n=2, user="第二段")
        clock.advance(timedelta(minutes=5))
        turn(store, sid="web_a", n=3, user="回到第一段")
        assert [c["session_id"] for c in store.conversations(USER)] == ["web_a", "web_b"]
        assert [c["turns"] for c in store.conversations(USER)] == [2, 1]
    finally:
        store.close()


# ---------------- 加密 ----------------


def test_nothing_readable_on_disk(tmp_path: Path, clock: FixedClock) -> None:
    store = make(tmp_path, clock)
    store.append(
        session_id="web_1",
        user_id=USER,
        user="给李四转 200 元，账号尾号 3456 PLAINTEXT-CANARY-7742",
        assistant="已受理：转 200.00 元。",
    )
    store.close()
    raw = (tmp_path / "history.sqlite3").read_bytes()
    for secret in ("给李四", "已受理", "PLAINTEXT-CANARY-7742", "200.00"):
        assert secret.encode() not in raw, secret
    # 表确实建好了（不是把数据悄悄丢掉了）
    db = sqlite3.connect(str(tmp_path / "history.sqlite3"))
    try:
        assert db.execute("SELECT COUNT(*) FROM turn_record").fetchone()[0] == 1
    finally:
        db.close()


def test_unreadable_conversations_are_pruned(tmp_path: Path, clock: FixedClock) -> None:
    """整段都解不开（例如换了 REF_VAULT_KEY、旧钥匙已经没了）：不崩，但清掉这种空壳。

    否则界面上会出现"有轮数、标题空白、点开没内容"的对话，看起来像历史坏了。
    """
    first = make(tmp_path, clock)
    first.append(session_id="web_1", user_id=USER, user="上一把钥匙写的", assistant="好")
    first.append(session_id="web_2", user_id=USER, user="上一把钥匙写的二", assistant="好")
    first.close()
    second = make(tmp_path, clock)  # 换了钥匙
    try:
        assert second.turns("web_1", USER) == []
        assert second.conversations(USER) == []
        assert second.count("web_1", USER) == 0
    finally:
        second.close()


def test_partially_damaged_conversation_is_kept(tmp_path: Path, clock: FixedClock) -> None:
    """只有个别轮次损坏的对话要留下：不能因为一行坏数据就把整段历史删掉。"""
    store = make(tmp_path, clock)
    try:
        turn(store)  # 第一轮正常，能解出摘要
        store._db.execute(
            "INSERT INTO turn_record (base_id, user_id, at, blob) VALUES (?, ?, ?, ?)",
            ("web_1", USER, clock.now().isoformat(), b"not-a-fernet-blob"),
        )
        store._db.commit()
        convs = store.conversations(USER)
        assert len(convs) == 1 and convs[0]["summary"] == "给李四转 200 元"
        assert len(store.turns("web_1", USER)) == 1  # 坏的那行被跳过
    finally:
        store.close()


# ---------------- 生命周期 ----------------


def test_expires_three_days_after_last_turn(tmp_path: Path, clock: FixedClock) -> None:
    store = make(tmp_path, clock)
    try:
        turn(store)
        clock.advance(HISTORY_TTL - timedelta(minutes=1))
        assert len(store.turns("web_1", USER)) == 1
        clock.advance(timedelta(minutes=2))  # 到期
        assert store.turns("web_1", USER) == []
        assert store.conversations(USER) == []
        assert store.count("web_1", USER) == 0
    finally:
        store.close()


def test_retention_slides_with_activity(tmp_path: Path, clock: FixedClock) -> None:
    """到期时间跟着最近一轮走：第三天又聊了一句，就再留三天。"""
    store = make(tmp_path, clock)
    try:
        turn(store, n=1)
        clock.advance(timedelta(days=2, hours=23))
        turn(store, n=2)
        clock.advance(timedelta(days=2))
        assert len(store.turns("web_1", USER)) == 2
        clock.advance(timedelta(days=1, minutes=1))
        assert store.turns("web_1", USER) == []
    finally:
        store.close()


def test_other_users_are_deleted_on_switch(tmp_path: Path, clock: FixedClock) -> None:
    store = make(tmp_path, clock)
    try:
        store.append(session_id="web_1", user_id=OTHER, user="别人的对话", assistant="好")
        store.append(session_id="web_2", user_id=USER, user="我的对话", assistant="好")
        assert store.delete_other_users(USER) == 1
        assert store.conversations(OTHER) == []
        assert len(store.conversations(USER)) == 1
    finally:
        store.close()


# ---------------- 容量 ----------------


def test_turn_limit_keeps_newest(tmp_path: Path, clock: FixedClock) -> None:
    store = make(tmp_path, clock)
    try:
        for i in range(MAX_TURNS + 3):
            turn(store, n=i, user=f"第 {i} 句")
        turns = store.turns("web_1", USER, limit=MAX_TURNS + 10)
        assert len(turns) == MAX_TURNS
        assert turns[-1]["user"] == f"第 {MAX_TURNS + 2} 句"
        assert turns[0]["user"] == "第 3 句"
    finally:
        store.close()


def test_conversation_limit_keeps_newest(tmp_path: Path, clock: FixedClock) -> None:
    store = make(tmp_path, clock)
    try:
        for i in range(MAX_CONVERSATIONS + 2):
            turn(store, sid=f"web_{i}", n=i, user=f"第 {i} 段")
            clock.advance(timedelta(seconds=1))
        ids = [c["session_id"] for c in store.conversations(USER, limit=100)]
        assert len(ids) == MAX_CONVERSATIONS
        assert ids[0] == f"web_{MAX_CONVERSATIONS + 1}"  # 最新的一段排在最前
        assert "web_0" not in ids and "web_1" not in ids
    finally:
        store.close()


def test_conversations_limit_argument(tmp_path: Path, clock: FixedClock) -> None:
    store = make(tmp_path, clock)
    try:
        for i in range(5):
            turn(store, sid=f"web_{i}", n=i, user=f"第 {i} 段")
            clock.advance(timedelta(seconds=1))
        assert len(store.conversations(USER, limit=2)) == 2
        assert store.conversations(USER, limit=0) == []
    finally:
        store.close()


# ---------------- 编号 ----------------


def test_base_id_of_strips_generation() -> None:
    assert base_id_of("web_abc") == "web_abc"
    assert base_id_of("web_abc-g1") == "web_abc"
    assert base_id_of("web_abc-g12") == "web_abc"
    assert base_id_of("web-g-abc") == "web-g-abc"  # 只去掉结尾的代数


def test_one_conversation_across_generations(tmp_path: Path, clock: FixedClock) -> None:
    """解锁后内部编号会加 `-g1`，回看时要归到同一段对话。"""
    store = make(tmp_path, clock)
    try:
        turn(store, sid="web_abc", n=1, user="锁之前")
        turn(store, sid="web_abc-g1", n=2, user="重新授权之后")
        convs = store.conversations(USER)
        assert len(convs) == 1 and convs[0]["turns"] == 2
        assert [t["user"] for t in store.turns("web_abc", USER)] == ["锁之前", "重新授权之后"]
        assert [t["user"] for t in store.turns("web_abc-g1", USER)] == ["锁之前", "重新授权之后"]
    finally:
        store.close()


def test_summary_is_truncated(tmp_path: Path, clock: FixedClock) -> None:
    store = make(tmp_path, clock)
    try:
        turn(store, user="请" * 200)
        assert len(store.conversations(USER)[0]["summary"]) == 60
    finally:
        store.close()


def test_summary_is_single_line(tmp_path: Path, clock: FixedClock) -> None:
    store = make(tmp_path, clock)
    try:
        turn(store, user="第一行\n第二行")
        assert store.conversations(USER)[0]["summary"] == "第一行 第二行"
    finally:
        store.close()


def test_cards_roundtrip_and_old_records_default_empty(tmp_path: Path, clock: FixedClock) -> None:
    """服务卡片随轮次存进历史，刷新后能画回来；没有卡片的旧记录读回空列表。"""
    store = make(tmp_path, clock)
    try:
        card = {"type": "balance", "account_tail": "1001", "available": "50800.00"}
        store.append(
            session_id="web_1",
            user_id=USER,
            user="我还有多少钱",
            assistant="余额见卡片。",
            trace_id="trc_0001",
            kind="reply",
            cards=[card],
        )
        turn(store, n=2)
        got = store.turns("web_1", USER)
        assert got[0]["cards"] == [card]
        assert got[1]["cards"] == []
    finally:
        store.close()
