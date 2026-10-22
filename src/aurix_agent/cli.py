"""命令行对话适配器（开发期用）：python -m aurix_agent.cli [--url …] [--session …]

只和运行时的对话接口通信。需要确认时，确认框出现在确认执行器的确认 UI 里
（另开一个终端运行 `python -m aurix_executor.cli`），在那里点确认、输入验证码；
这里的对话会等到你在确认框里操作完再给出结果。聊天里说"确认"、发验证码都不算确认。
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable
from typing import Any

import httpx

# 确认框最多等 5 分钟（操作有效期），再留一点余量
CHAT_TIMEOUT_SECONDS = 360.0


Out = Callable[[str], None]


def _print_reply(body: dict[str, Any], out: Out) -> None:
    out(f"Aurix：{body.get('reply', '')}")
    for i, option in enumerate(body.get("options") or [], start=1):
        out(f"  [{i}] {option}")


def _outbox(http: httpx.Client, session: str, out: Out) -> None:
    try:
        r = http.get(f"/sessions/{session}/outbox")
        u = http.get("/outbox")
    except httpx.HTTPError:
        return
    if r.status_code == 200:
        for msg in r.json().get("messages", []):
            out(f"Aurix（提醒）：{msg}")
    if u.status_code == 200:
        for msg in u.json().get("messages", []):
            out(f"Aurix（提醒）：{msg.get('text', '')}")
            for i, option in enumerate(msg.get("options") or [], start=1):
                out(f"  [{i}] {option}")


def run(
    http: httpx.Client, session: str, *, read: Callable[[str], str] = input, out: Out = print
) -> int:
    out("Aurix 命令行对话。输入 exit 退出。需要确认的操作请在确认执行器的确认框里完成。")
    while True:
        _outbox(http, session, out)
        try:
            text = read("你：").strip()
        except (EOFError, KeyboardInterrupt):
            out("")
            return 0
        if text.lower() in ("exit", "quit"):
            return 0
        if not text:
            continue
        try:
            r = http.post("/chat", json={"session_id": session, "text": text})
        except httpx.HTTPError as e:
            out(f"（连不上运行时：{type(e).__name__}）")
            continue
        body = r.json()
        if r.status_code != 200:
            out(f"（{body.get('code')}：{body.get('message')}）")
            continue
        _print_reply(body, out)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m aurix_agent.cli", description="Aurix 命令行对话"
    )
    parser.add_argument("--url", default="http://127.0.0.1:8100", help="运行时地址")
    parser.add_argument("--session", default="cli", help="会话编号")
    args = parser.parse_args(argv)
    with httpx.Client(base_url=args.url, timeout=CHAT_TIMEOUT_SECONDS) as http:
        return run(http, args.session)


if __name__ == "__main__":
    sys.exit(main())
