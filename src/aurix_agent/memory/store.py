"""长期记忆（`docs/Agent详细设计.md` §11）：关系与偏好，跨会话按用户保存。

| 表 | 内容 |
|---|---|
| `relations` | 关系标签（爱人 / 妈妈）→ `payee_id`、称呼、生日（MM-DD） |
| `preferences` | 默认付款账户、称呼 |
| `facts_log` | 每次变更的来源（哪个计划、哪一轮）与变更内容 |

- 只存 `payee_id`，不存号码明文（§1.8）；称呼、关系、生日只能来自用户原话（计划校验负责）；
- 写入口只有 `apply`，必须带用户在 `memory_write` 确认框里同意后得到的 `LocalApproval`，
  且哈希与本次变更一致；大模型没有直接写记忆的工具，工具返回的内容进不来（§11 防记忆投毒）。
"""

from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import dataclass
from typing import Any

from aurix_agent.local_change import LocalApproval, LocalChangeError
from aurix_common.clock import Clock

MAX_RELATIONS = 20
MAX_LABEL_LEN = 10
MAX_NAME_LEN = 20
# 允许记住的偏好：键 → 显示名
PREFERENCE_KEYS: dict[str, str] = {"default_account": "默认付款账户", "nickname": "称呼"}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS relations (
    user_id TEXT NOT NULL, label TEXT NOT NULL, payee_id TEXT, name TEXT, birthday TEXT,
    updated_at TEXT NOT NULL, PRIMARY KEY (user_id, label)
);
CREATE TABLE IF NOT EXISTS preferences (
    user_id TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL, updated_at TEXT NOT NULL,
    PRIMARY KEY (user_id, key)
);
CREATE TABLE IF NOT EXISTS facts_log (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT NOT NULL, at TEXT NOT NULL,
    op TEXT NOT NULL, entry TEXT NOT NULL, source TEXT NOT NULL
);
"""


@dataclass(frozen=True)
class Relation:
    label: str
    payee_id: str | None
    name: str | None
    birthday: str | None  # MM-DD

    def view(self) -> dict[str, Any]:
        return {
            "relation": self.label,
            "payee_id": self.payee_id,
            "name": self.name,
            "birthday": self.birthday,
        }


def relation_change(args: dict[str, Any]) -> dict[str, Any]:
    """remember_relation 的变更内容（确认框绑定的就是它）。"""
    return {
        "relation": str(args["relation"]),
        "payee_id": args.get("payee_id"),
        "name": args.get("name"),
        "birthday": normalize_birthday(args.get("birthday")),
    }


def preference_change(args: dict[str, Any]) -> dict[str, Any]:
    return {"key": str(args["key"]), "value": str(args["value"])}


def forget_change(args: dict[str, Any]) -> dict[str, Any]:
    return {"relation": args.get("relation"), "preference": args.get("preference")}


def memory_change(tool: str, args: dict[str, Any]) -> dict[str, Any]:
    if tool == "remember_relation":
        return relation_change(args)
    if tool == "remember_preference":
        return preference_change(args)
    if tool == "forget_memory":
        return forget_change(args)
    raise LocalChangeError("TOOL_UNKNOWN", f"不是记忆工具：{tool}")


def normalize_birthday(value: Any) -> str | None:
    """生日只存月日：接受 MM-DD 或 YYYY-MM-DD，其它返回 None（交给校验报错）。"""
    if not isinstance(value, str):
        return None
    v = value.strip()
    if len(v) == 10 and v[4] == "-":
        v = v[5:]
    if len(v) == 5 and v[2] == "-" and v[:2].isdigit() and v[3:].isdigit():
        month, day = int(v[:2]), int(v[3:])
        if 1 <= month <= 12 and 1 <= day <= 31:
            return v
    return None


class MemoryStore:
    def __init__(self, clock: Clock, path: str = ":memory:") -> None:
        self._clock = clock
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.executescript(_SCHEMA)
        self._lock = threading.RLock()

    def close(self) -> None:
        self._db.close()

    # ---- 读 ----

    def relations(self, user_id: str) -> list[Relation]:
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM relations WHERE user_id = ? ORDER BY label", (user_id,)
            ).fetchall()
        return [Relation(r["label"], r["payee_id"], r["name"], r["birthday"]) for r in rows]

    def relation(self, user_id: str, label: str) -> Relation | None:
        return next((r for r in self.relations(user_id) if r.label == label), None)

    def preferences(self, user_id: str) -> dict[str, str]:
        with self._lock:
            rows = self._db.execute(
                "SELECT key, value FROM preferences WHERE user_id = ? ORDER BY key", (user_id,)
            ).fetchall()
        return {r["key"]: r["value"] for r in rows}

    def log(self, user_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM facts_log WHERE user_id = ? ORDER BY seq", (user_id,)
            ).fetchall()
        return [
            {"at": r["at"], "op": r["op"], "entry": json.loads(r["entry"]), "source": r["source"]}
            for r in rows
        ]

    def view(self, user_id: str) -> dict[str, Any]:
        """给上下文与审计的视图：只有 ID、称呼、关系、生日与偏好，没有号码。"""
        return {
            "relations": [r.view() for r in self.relations(user_id)],
            "preferences": self.preferences(user_id),
        }

    # ---- 写（必须有用户确认） ----

    def apply(
        self,
        user_id: str,
        tool: str,
        change: dict[str, Any],
        *,
        approval: LocalApproval,
        source: str,
    ) -> dict[str, Any]:
        """按确认过的变更写入，返回写入后的条目（审计与回复用）。"""
        approval.check(tool, change)
        now = self._clock.now().isoformat()
        with self._lock:
            if tool == "remember_relation":
                out = self._upsert_relation(user_id, change, now)
            elif tool == "remember_preference":
                if change["key"] not in PREFERENCE_KEYS:
                    raise LocalChangeError("PREFERENCE_UNKNOWN", "不支持的偏好")
                self._db.execute(
                    "INSERT INTO preferences (user_id, key, value, updated_at) VALUES (?,?,?,?)"
                    " ON CONFLICT (user_id, key) DO UPDATE SET value = excluded.value,"
                    " updated_at = excluded.updated_at",
                    (user_id, change["key"], change["value"], now),
                )
                out = dict(change)
            elif tool == "forget_memory":
                out = self._forget(user_id, change)
            else:
                raise LocalChangeError("TOOL_UNKNOWN", f"不是记忆工具：{tool}")
            self._db.execute(
                "INSERT INTO facts_log (user_id, at, op, entry, source) VALUES (?,?,?,?,?)",
                (user_id, now, tool, json.dumps(out, ensure_ascii=False), source),
            )
        return out

    def _upsert_relation(self, user_id: str, change: dict[str, Any], now: str) -> dict[str, Any]:
        label = change["relation"]
        old = self.relation(user_id, label)
        if old is None and len(self.relations(user_id)) >= MAX_RELATIONS:
            raise LocalChangeError("MEMORY_QUOTA", f"最多记住 {MAX_RELATIONS} 个关系")
        # 只更新这次说到的字段：先记住"爱人是张三"，之后再记生日，不会把收款人抹掉
        merged = Relation(
            label,
            change.get("payee_id") or (old.payee_id if old else None),
            change.get("name") or (old.name if old else None),
            change.get("birthday") or (old.birthday if old else None),
        )
        self._db.execute(
            "INSERT INTO relations (user_id, label, payee_id, name, birthday, updated_at)"
            " VALUES (?,?,?,?,?,?) ON CONFLICT (user_id, label) DO UPDATE SET"
            " payee_id = excluded.payee_id, name = excluded.name, birthday = excluded.birthday,"
            " updated_at = excluded.updated_at",
            (user_id, label, merged.payee_id, merged.name, merged.birthday, now),
        )
        return merged.view()

    def _forget(self, user_id: str, change: dict[str, Any]) -> dict[str, Any]:
        if change.get("relation"):
            cur = self._db.execute(
                "DELETE FROM relations WHERE user_id = ? AND label = ?",
                (user_id, change["relation"]),
            )
        elif change.get("preference"):
            cur = self._db.execute(
                "DELETE FROM preferences WHERE user_id = ? AND key = ?",
                (user_id, change["preference"]),
            )
        else:
            raise LocalChangeError("ARG_MISSING", "要忘掉哪一条记忆？")
        if cur.rowcount == 0:
            raise LocalChangeError("MEMORY_NOT_FOUND", "没有这条记忆")
        return {k: v for k, v in change.items() if v}
