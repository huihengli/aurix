"""命令行确认框适配器（开发期用）：`python -m aurix_executor.cli`。

它是确认 UI 通道的一个渠道适配器，和以后的网页确认框实现同一组 `/ui/*` 接口：
1. 先做授权接入：在终端里粘贴授权编号和两枚令牌（不回显），提交给执行器；
2. 然后轮询待确认的确认框，画出来，读取用户的选择；需要验证码时由用户在这里输入（不回显）。

它只和执行器通信，不连运行时；令牌和验证码只经过这个终端和执行器。
"""

from __future__ import annotations

import argparse
import getpass
import sys
import time
from collections.abc import Callable
from typing import Any

import httpx

from aurix_executor.app import UI_HEADER

Prompt = Callable[[str], str]


def render_text(d: dict[str, Any]) -> str:
    """把确认框模型画成终端文本。只用模型里的内容，不加任何别的说明。"""
    minutes, seconds = divmod(int(d["remaining_seconds"]), 60)
    lines = [f"┌ {d['title']}    剩余 {minutes:02d}:{seconds:02d}", f"│ {d['notice']}"]
    if d.get("style") == "urgent":
        lines.append("│ ⚡ 紧急操作：一键确认")
    for row in d.get("rows", []):
        mark = "✎ " if row.get("free_text") else ""
        lines.append(f"│ {mark}{row['label']}：{row['value']}")
    for i, step in enumerate(d.get("steps", [])):
        lines.append(f"│ {step['title']}")
        for row in step.get("rows", []):
            mark = "✎ " if row.get("free_text") else ""
            lines.append(f"│     {mark}{row['label']}：{row['value']}")
        for note in step.get("notes", []):
            lines.append(f"│     · {note}")
        if i < len(d["steps"]) - 1:
            lines.append("│")
    if d.get("risks"):
        lines.append("│ ⚠ 风险提示")
        for r in d["risks"]:
            lines.append(f"│  · [{r['severity']}] {r['message']}")
    for note in d.get("notes", []):
        lines.append(f"│ {note}")
    if d.get("requires_otp"):
        left = d.get("attempts_left")
        extra = f"（剩余尝试 {left} 次）" if left is not None else ""
        lines.append(f"│ {d.get('otp_hint') or ''}{extra}")
    if d.get("message"):
        lines.append(f"│ » {d['message']}")
    lines.append("└")
    return "\n".join(lines)


class CliAdapter:
    def __init__(
        self,
        base_url: str,
        *,
        transport: httpx.BaseTransport | None = None,
        ask: Prompt = input,
        ask_secret: Prompt = getpass.getpass,
        out: Callable[[str], None] = print,
    ) -> None:
        self._http = httpx.Client(base_url=base_url, timeout=30, transport=transport)
        self._ask = ask
        self._ask_secret = ask_secret
        self._out = out
        self._session: str | None = None

    def authorize(self) -> bool:
        grant_id = self._ask("授权编号（grt_…）：").strip()
        agent_token = self._ask_secret("Agent 令牌（lt_a_…，不回显）：").strip()
        executor_token = self._ask_secret("执行器令牌（lt_x_…，不回显）：").strip()
        r = self._http.post(
            "/ui/authorize",
            json={
                "grant_id": grant_id,
                "agent_token": agent_token,
                "executor_token": executor_token,
            },
        )
        body = r.json()
        if not body.get("ok"):
            self._out(f"授权失败：{body.get('message')}")
            return False
        self._session = str(body["ui_session"])
        self._out(f"授权成功，有效期至 {body['expires_at']}")
        self._out(f"本次执行器审计公钥指纹：{body.get('audit_key_id')}（请记下，用于事后核对审计）")
        return True

    def _headers(self) -> dict[str, str]:
        return {UI_HEADER: self._session or ""}

    def pending(self) -> list[dict[str, Any]]:
        r = self._http.get("/ui/dialogs", headers=self._headers())
        dialogs = r.json().get("dialogs", [])
        return [d for d in dialogs if d.get("state") == "awaiting_user"]

    def handle(self, dialog: dict[str, Any]) -> dict[str, Any]:
        """画出一个确认框，读取用户选择并提交；验证码错误时在同一个框里重输。"""
        d = dialog
        while d.get("state") == "awaiting_user":
            self._out(render_text(d))
            choice = self._ask("[c] 确认并执行  [r] 拒绝  [x] 关闭：").strip().lower()
            action = {"c": "confirm", "r": "reject", "x": "close"}.get(choice)
            if action is None:
                continue
            body: dict[str, Any] = {"nonce": d["nonce"], "action": action}
            if action == "confirm" and d.get("requires_otp"):
                code = self._ask_secret("短信验证码（6 位，不回显）：").strip()
                if not (len(code) == 6 and code.isdigit()):
                    self._out("请输入 6 位数字验证码")
                    continue
                body["otp"] = code
            r = self._http.post(
                f"/ui/dialogs/{d['confirmation_id']}/action", json=body, headers=self._headers()
            )
            d = r.json()
            if "state" not in d:
                self._out(f"操作未完成：{d.get('message')}")
                d = self._http.get(
                    f"/ui/dialogs/{dialog['confirmation_id']}", headers=self._headers()
                ).json()
        self._out(f"结果：{d.get('closed_status')}")
        return d

    def run(self, poll_seconds: float = 1.0) -> None:
        seen: set[str] = set()
        self._out("等待确认请求…（Ctrl+C 退出）")
        while True:
            for d in self.pending():
                if d["confirmation_id"] not in seen:
                    seen.add(d["confirmation_id"])
                    self.handle(d)
            time.sleep(poll_seconds)


def main(argv: list[str] | None = None) -> int:
    from aurix_common.config import ExecutorSettings

    settings = ExecutorSettings()
    parser = argparse.ArgumentParser(description="Aurix 命令行确认框")
    parser.add_argument(
        "--url", default=f"http://{settings.executor_host}:{settings.executor_port}"
    )
    args = parser.parse_args(argv)
    cli = CliAdapter(args.url)
    if not cli.authorize():
        return 1
    try:
        cli.run()
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
