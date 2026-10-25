"""澜台联调夹具。

令牌由用户本人在澜台前端"助手授权"页签发后，手动填入 `.env` 的 `LANTAI_AGENT_TOKEN`；
测试代码不登录、不签发授权、不调用澜台的用户通道或管理接口——Aurix 的代码（含测试）
不具备扮演用户或管理员的能力。

运行条件：设置 `LANTAI_IT=1`，并在 `.env` 配好 `BANK_BASE_URL` 与 `LANTAI_AGENT_TOKEN`；否则跳过。
不要求先重置数据，可在同一批数据上重复运行（断言方式见 test_lantai_v1_live.py 模块说明）。
如果用户在澜台重置了数据，需重新签发令牌（重置会清空全部令牌）。
每个用例结束时取消本用例 prepare 出来、仍未终态的操作，避免占满 20 笔待处理名额。

留意澜台的限频（接口文档 §2）：每令牌 300 次/分钟、转账预处理 + 风险预检每用户 60 次/10 分钟。
**短时间内反复整批重跑**会把预检桶用光，表现为成片的 `RATE_LIMITED`（429）失败——那不是代码坏了：
按响应里的 `details.retry_after_seconds` 等一会儿（预检桶最长 10 分钟）再跑一次即可。
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator

import pytest

from aurix_agent.bank import BankClient, BankError, create_bank_client
from aurix_common.config import RuntimeSettings

ENABLED = os.environ.get("LANTAI_IT") == "1"


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    reason = ""
    if not ENABLED:
        reason = "未设置 LANTAI_IT=1，跳过澜台联调"
    elif RuntimeSettings().lantai_agent_token is None:
        reason = "未在 .env 配置 LANTAI_AGENT_TOKEN，跳过澜台联调"
    for item in items:
        if "integration" in item.path.parts:
            item.add_marker(pytest.mark.lantai)
            if reason:
                item.add_marker(pytest.mark.skip(reason=reason))


@pytest.fixture
async def bank() -> AsyncIterator[BankClient]:
    async with create_bank_client(RuntimeSettings()) as client:
        try:
            yield client
        finally:
            for op in client.pending.active():
                try:
                    await client.cancel_operation(op.operation_id)
                except BankError:
                    pass  # 已被处理或已过期；5 分钟后也会自然过期
